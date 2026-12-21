"""Offline FastMCP contracts for the aggregated coaching-context read tool."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application import (  # type: ignore[import-untyped]
    coaching_context_service as context_module,
)
from pacebase.application.activity_feedback_service import (  # type: ignore[import-untyped]
    ActivityFeedbackService,
)
from pacebase.application.coaching_context_service import (  # type: ignore[import-untyped]
    CoachingContextService,
)
from pacebase.application.plan_adherence_service import (  # type: ignore[import-untyped]
    PlanAdherenceService,
)
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.activity_feedback import ActivityFeedback  # type: ignore[import-untyped]
from pacebase.domain.entities import DailyWellness  # type: ignore[import-untyped]

AS_OF = date(2026, 12, 10)
WEEK_START = date(2026, 12, 7)
UTC = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by coaching-context tests")


class _FixedClock:
    def __init__(self, day: date) -> None:
        self._now = datetime.combine(day, datetime.min.time(), tzinfo=UTC)

    def now(self, tz: ZoneInfo | None = None) -> datetime:
        return self._now.astimezone(tz) if tz is not None else self._now


def _make_server(
    repository: SQLiteRepository,
    *,
    tz: ZoneInfo = UTC,
    today: date = AS_OF,
    with_feedback: bool = True,
) -> tuple[Any, PlanningService, PlanAdherenceService]:
    query = QueryService(repository=repository, tz=tz)
    planning = PlanningService(
        repository=repository,
        gpx_parser=_NoGpxParser(),
        tz=tz,
        clock=_FixedClock(today),
        progress_source=query,
    )
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=query,
        tz=tz,
    )
    feedback = ActivityFeedbackService(repository=repository) if with_feedback else None
    context = CoachingContextService(
        planning_service=planning,
        query_service=query,
        plan_adherence_service=adherence,
        activity_feedback_service=feedback,
        tz=tz,
    )
    server = create_server(
        query,
        planning_service=planning,
        plan_adherence_service=adherence,
        coaching_context_service=context,
    )
    return server, planning, adherence


def _make_controlled_server(
    repository: SQLiteRepository,
    *,
    tz: ZoneInfo = UTC,
    today: date = AS_OF,
    with_feedback: bool = True,
) -> tuple[Any, PlanningService, PlanAdherenceService, QueryService]:
    """Like ``_make_server`` but pins the query clock for readiness windows."""
    query = QueryService(repository=repository, tz=tz)
    query._today = lambda: today  # type: ignore[method-assign]
    planning = PlanningService(
        repository=repository,
        gpx_parser=_NoGpxParser(),
        tz=tz,
        clock=_FixedClock(today),
        progress_source=query,
    )
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=query,
        tz=tz,
    )
    feedback = ActivityFeedbackService(repository=repository) if with_feedback else None
    context = CoachingContextService(
        planning_service=planning,
        query_service=query,
        plan_adherence_service=adherence,
        activity_feedback_service=feedback,
        tz=tz,
    )
    server = create_server(
        query,
        planning_service=planning,
        plan_adherence_service=adherence,
        coaching_context_service=context,
    )
    return server, planning, adherence, query


async def _tool(server: Any, name: str) -> Any:
    for tool in await server._inner.list_tools():
        if tool.name == name:
            return tool
    raise AssertionError(f"tool {name!r} not registered")


async def _invoke(server: Any, **kwargs: Any) -> dict[str, Any]:
    tool = await _tool(server, "get_coaching_context")
    result = await tool.run(kwargs)
    assert result.structured_content is not None
    return result.structured_content


async def _create_goal(
    planning: PlanningService,
    *,
    event: str,
    goal_type: str,
    target_date: date | None = None,
    distance_m: float | None = None,
    metric: str | None = None,
    unit: str | None = None,
    period: str | None = None,
    target_min: float | None = None,
    effective_start: date | None = None,
) -> int:
    goal = await planning.create_goal(
        event=event,
        target_date=target_date,
        distance_m=distance_m,
        ascent_m=None,
        status="active",
        gpx_xml=None,
        goal_type=goal_type,
        metric=metric,
        unit=unit,
        period=period,
        target_min=target_min,
        effective_start=effective_start,
    )
    assert goal.id is not None
    return goal.id


async def _insert_activities(repository: SQLiteRepository, rows: Sequence[tuple[Any, ...]]) -> None:
    for row in rows:
        await repository._db.execute(
            "INSERT INTO activities (id, source, external_id, type, start_time, "
            "duration, distance, elevation_gain) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
    await repository._db.commit()


def _plan_payload(*, workout_count: int = 2, include_next_week: bool = False) -> dict[str, Any]:
    workouts = [
        {
            "scheduled_date": AS_OF.isoformat(),
            "sport": "running",
            "workout_type": "easy",
            "distance_min_m": 8000,
            "distance_max_m": 10000,
        }
        for _ in range(workout_count)
    ]
    weeks: list[dict[str, Any]] = [
        {
            "week_start": WEEK_START.isoformat(),
            "purpose": "build",
            "targets": [{"metric": "run_distance", "unit": "m", "min": 30000, "max": 35000}],
            "workouts": workouts,
        }
    ]
    if include_next_week:
        weeks.append(
            {
                "week_start": "2026-12-14",
                "purpose": "recovery",
                "workouts": [
                    {
                        "scheduled_date": "2026-12-15",
                        "sport": "running",
                        "workout_type": "recovery",
                        "duration_min_s": 1800,
                    },
                    {
                        "scheduled_date": "2026-12-16",
                        "sport": "running",
                        "workout_type": "intervals",
                        "priority": "high",
                        "distance_min_m": 6000,
                        "distance_max_m": 8000,
                    },
                ],
            }
        )
    return {"title": "Coaching context build", "weeks": weeks}


async def _create_active_plan(
    planning: PlanningService,
    *,
    goal_ids: Sequence[int] = (),
    workout_count: int = 2,
    include_next_week: bool = False,
) -> int:
    plan = await planning.create_training_plan_v2(
        goal_ids=goal_ids,
        **_plan_payload(workout_count=workout_count, include_next_week=include_next_week),
    )
    assert plan.id is not None
    activated = await planning.activate_training_plan(plan.id, expected_version=0)
    assert activated.status == "active"
    return plan.id


async def _create_plan_with_weeks(
    planning: PlanningService,
    *,
    weeks: Sequence[dict[str, Any]],
    goal_ids: Sequence[int] = (),
) -> int:
    plan = await planning.create_training_plan_v2(
        title="Anchored plan",
        goal_ids=goal_ids,
        weeks=list(weeks),
    )
    assert plan.id is not None
    activated = await planning.activate_training_plan(plan.id, expected_version=0)
    assert activated.status == "active"
    return plan.id


def _consecutive_weeks(start: date, count: int) -> list[dict[str, Any]]:
    return [
        {
            "week_start": (start + timedelta(days=7 * index)).isoformat(),
            "purpose": f"week-{index + 1}",
        }
        for index in range(count)
    ]


@pytest.mark.asyncio
async def test_coaching_context_registered_and_no_plan_daily(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning, _adherence = _make_server(migrated_db)
    names = {tool.name for tool in await server.list_tools()}
    assert "get_coaching_context" in names
    tool = await _tool(server, "get_coaching_context")
    assert tool.parameters is not None
    assert tool.output_schema is not None

    payload = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())

    assert payload["schema_version"] == "3.0"
    assert payload["scope"] == "daily"
    assert payload["as_of"] == AS_OF.isoformat()
    assert payload["timezone"] == "UTC"
    assert payload["plan"]["active_plan_id"] is None
    assert payload["plan"]["todays_workouts"] == []
    assert payload["plan"]["basis"] == "current_known_plan"
    assert payload["plan"]["historical_date_requested"] is False
    assert "no_active_plan" in payload["warnings"]
    assert "no_upcoming_races" in payload["warnings"]
    assert "active_plan" in payload["missing"]
    profile = payload["athlete"]["profile"]
    assert profile is not None
    assert profile["primary_sport"] is None
    assert profile["secondary_sports"] == []
    assert payload["recovery"]["insufficient_data"] is True
    assert payload["training"]["rolling_7d"] is not None
    assert payload["training"]["rolling_28d"] is not None
    assert payload["goals"] == {
        "active": [],
        "active_truncated": False,
        "upcoming_races": [],
        "upcoming_races_truncated": False,
        "progress": [],
        "progress_truncated": False,
    }


@pytest.mark.asyncio
async def test_daily_context_includes_multiple_goals_and_distinct_plan_targets(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    race_id = await _create_goal(
        planning,
        event="Distant trail race",
        goal_type="race",
        target_date=date(2027, 6, 1),
        distance_m=50000,
    )
    volume_id = await _create_goal(
        planning,
        event="Weekly volume",
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=30000,
    )
    plan_id = await _create_active_plan(planning, goal_ids=(race_id,), include_next_week=True)

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())

    active_ids = [goal["id"] for goal in daily["goals"]["active"]]
    assert active_ids == [race_id, volume_id]
    assert [race["id"] for race in daily["goals"]["upcoming_races"]] == [race_id]
    assert daily["plan"]["active_plan_id"] == plan_id
    assert daily["plan"]["weekly_targets"][0]["metric"] == "run_distance"
    assert daily["plan"]["weekly_targets"][0]["min"] == 30000
    assert daily["plan"]["todays_workouts"][0]["sport"] == "running"
    # Aspirational goals are distinct from stored plan targets.
    assert daily["goals"]["active"][1]["metric"] == "run_distance"
    assert daily["goals"]["active"][1]["target_min"] == 30000
    assert daily["plan"]["weekly_targets"][0]["id"] != daily["goals"]["active"][1]["id"]

    selected_daily = await _invoke(
        server, scope="daily", target_date=AS_OF.isoformat(), goal_id=volume_id
    )
    assert selected_daily["goals"]["selected"]["id"] == volume_id

    weekly = await _invoke(server, scope="weekly", target_date=AS_OF.isoformat())
    assert weekly["plan"]["current_week"]["week_start"] == WEEK_START.isoformat()
    assert weekly["plan"]["next_week"]["week_start"] == "2026-12-14"
    assert weekly["plan"]["todays_workouts"]
    assert [session["workout_type"] for session in weekly["plan"]["upcoming_key_sessions"]] == [
        "intervals"
    ]
    assert weekly["plan"]["weekly_targets"][0]["metric"] == "run_distance"
    assert weekly["adherence"]["available"] is True
    assert weekly["adherence"]["window"]["start"] == WEEK_START.isoformat()
    assert weekly["adherence"]["window"]["end"] == "2026-12-13"
    assert weekly["adherence"]["comparison"]["current_basis"] == "live_plan"
    assert weekly["adherence"]["provider_coverage"]["status"] == "uncovered"
    assert weekly["athlete"]["active_constraints"] == []


@pytest.mark.asyncio
async def test_race_scope_returns_distant_race_with_readiness_limitation(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    race_id = await _create_goal(
        planning,
        event="Far horizon race",
        goal_type="race",
        target_date=date(2027, 6, 1),
        distance_m=50000,
    )
    await _create_active_plan(planning, goal_ids=(race_id,))

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat())

    assert race["goals"]["selected"]["id"] == race_id
    assert race["goals"]["selected"]["target_date"] == "2027-06-01"
    assert "race_beyond_readiness_horizon" in race["limitations"]
    assert race["preparation"]["readiness"] == {
        "available": False,
        "reason": "race_beyond_readiness_horizon",
        "horizon_days": 62,
        "days_until_target": 173,
    }
    assert race["preparation"]["goal_progress"]["goal_id"] == race_id
    assert race["adherence"]["available"] is True

    selected = await _invoke(server, scope="race", target_date=AS_OF.isoformat(), goal_id=race_id)
    assert selected["goals"]["selected"]["id"] == race_id


@pytest.mark.asyncio
async def test_local_date_boundaries_use_athlete_timezone(
    migrated_db: SQLiteRepository,
) -> None:
    auckland = ZoneInfo("Pacific/Auckland")
    server, planning, _adherence = _make_server(migrated_db, tz=auckland)
    race_id = await _create_goal(
        planning,
        event="Local boundary race",
        goal_type="race",
        target_date=date(2027, 6, 1),
        distance_m=42000,
    )
    await _create_active_plan(planning, goal_ids=(race_id,))
    # 20:00Z on 2026-12-09 is 09:00 on 2026-12-10 in Auckland (+13).
    # 20:00Z on 2026-12-10 is 09:00 on 2026-12-11 and stays outside as_of.
    await _insert_activities(
        migrated_db,
        (
            (1, "intervals", "local-1", "Run", "2026-12-09T20:00:00+00:00", 2400, 8000.0, 50.0),
            (2, "intervals", "local-2", "Run", "2026-12-10T20:00:00+00:00", 1800, 5000.0, 20.0),
        ),
    )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())

    assert daily["timezone"] == "Pacific/Auckland"
    assert daily["training"]["calendar_week_to_date"]["start_date"] == WEEK_START.isoformat()
    assert daily["training"]["calendar_week_to_date"]["end_date"] == AS_OF.isoformat()
    sessions = daily["training"]["recent_sessions"]
    assert [session["external_id"] for session in sessions] == ["local-1"]
    assert sessions[0]["local_date"] == AS_OF.isoformat()


@pytest.mark.asyncio
async def test_payload_is_bounded_and_excludes_raw_plan_detail(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    race_id = await _create_goal(
        planning,
        event="Bounded race",
        goal_type="race",
        target_date=date(2027, 6, 1),
        distance_m=50000,
    )
    await _create_active_plan(planning, goal_ids=(race_id,), workout_count=25)
    await _insert_activities(
        migrated_db,
        tuple(
            (
                index,
                "intervals",
                f"bulk-{index}",
                "Run",
                f"2026-12-{(index % 9) + 1:02d}T06:00:00+00:00",
                1800,
                5000.0,
                10.0,
            )
            for index in range(1, 16)
        ),
    )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    assert len(daily["training"]["recent_sessions"]) == 10
    assert "recent_sessions_truncated" in daily["warnings"]
    assert len(daily["plan"]["todays_workouts"]) == 10
    assert "todays_workouts_truncated" in daily["warnings"]
    assert "weeks" not in daily["plan"]
    assert "blocks" not in daily["plan"]

    weekly = await _invoke(server, scope="weekly", target_date=AS_OF.isoformat())
    assert len(weekly["plan"]["current_week"]["workouts"]) == 20
    assert weekly["plan"]["current_week"]["workout_count"] == 25

    serialized = repr(daily)
    for forbidden in ("gpx_xml", "streams", "route"):
        assert forbidden not in serialized


@pytest.mark.asyncio
async def test_season_scope_returns_long_term_summary_and_bounded_plan_outline(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    race_id = await _create_goal(
        planning,
        event="Season race",
        goal_type="race",
        target_date=date(2027, 6, 1),
        distance_m=50000,
    )
    await _create_active_plan(planning, goal_ids=(race_id,), include_next_week=True)

    season = await _invoke(server, scope="season", target_date=AS_OF.isoformat())

    assert season["training"]["athlete_summary"] is not None
    assert len(season["training"]["weekly_history"]) <= 12
    assert season["plan"]["weeks"][0]["week_start"] == WEEK_START.isoformat()
    assert "workouts" not in season["plan"]["weeks"][0]
    assert "adherence" not in season
    assert season["goals"]["upcoming_races"][0]["id"] == race_id


@pytest.mark.asyncio
async def test_flexible_workouts_use_parent_week_and_keep_unscheduled_assignment(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Flexible assignment",
        weeks=[
            {
                "week_start": WEEK_START.isoformat(),
                "workouts": [
                    {
                        "sport": "running",
                        "workout_type": "easy",
                        "flexible": True,
                        "description": "Undated flexible easy run",
                        "intensity": {
                            "method": "rpe",
                            "scale": "0-10",
                            "unit": "rpe",
                            "min": 3,
                            "max": 5,
                        },
                    },
                    {
                        "scheduled_date": AS_OF.isoformat(),
                        "sport": "running",
                        "workout_type": "easy",
                        "description": "Scheduled easy run",
                    },
                ],
            },
            {
                "week_start": "2026-12-14",
                "workouts": [
                    {
                        "sport": "running",
                        "workout_type": "long",
                        "flexible": True,
                        "description": "Future flexible long run",
                    }
                ],
            },
        ],
    )
    assert plan.id is not None
    await planning.activate_training_plan(plan.id, expected_version=0)

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    descriptions = {workout["description"] for workout in daily["plan"]["todays_workouts"]}
    assert descriptions == {"Undated flexible easy run", "Scheduled easy run"}
    workouts = {workout["description"]: workout for workout in daily["plan"]["todays_workouts"]}
    flexible = workouts["Undated flexible easy run"]
    assert flexible["scheduled_date"] is None
    assert flexible["assignment"] == "flexible_week"
    assert flexible["week_start"] == WEEK_START.isoformat()
    assert flexible["planned"]["intensity_unit"] == "rpe"
    scheduled = workouts["Scheduled easy run"]
    assert scheduled["scheduled_date"] == AS_OF.isoformat()
    assert scheduled["assignment"] == "scheduled"


@pytest.mark.asyncio
async def test_today_status_filtering_is_explicit(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    statuses = ["planned", "completed", "modified", "skipped", "cancelled"]
    plan = await planning.create_training_plan_v2(
        title="Today statuses",
        weeks=[
            {
                "week_start": WEEK_START.isoformat(),
                "workouts": [
                    {
                        "scheduled_date": AS_OF.isoformat(),
                        "sport": "running",
                        "workout_type": "easy",
                        "description": f"Today {status}",
                        "status": status,
                    }
                    for status in statuses
                ],
            }
        ],
    )
    assert plan.id is not None
    await planning.activate_training_plan(plan.id, expected_version=0)

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    observed = {workout["status"] for workout in daily["plan"]["todays_workouts"]}
    assert observed == {"planned", "completed", "modified", "skipped"}
    assert "cancelled" not in observed


@pytest.mark.asyncio
async def test_key_sessions_are_planned_only_and_weekly_targets_are_bounded(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    targets = [{"metric": "run_distance", "unit": "m", "min": 1000, "max": 2000} for _ in range(12)]
    plan = await planning.create_training_plan_v2(
        title="Bounded targets",
        weeks=[
            {
                "week_start": WEEK_START.isoformat(),
                "targets": targets,
            },
            {
                "week_start": "2026-12-14",
                "workouts": [
                    {
                        "scheduled_date": "2026-12-15",
                        "sport": "running",
                        "workout_type": "intervals",
                        "priority": "high",
                    },
                    {
                        "scheduled_date": "2026-12-16",
                        "sport": "running",
                        "workout_type": "intervals",
                        "priority": "high",
                        "status": "skipped",
                    },
                ],
            },
        ],
    )
    assert plan.id is not None
    await planning.activate_training_plan(plan.id, expected_version=0)

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    assert len(daily["plan"]["weekly_targets"]) == 10
    assert daily["plan"]["weekly_targets_truncated"] is True

    assert [session["scheduled_date"] for session in daily["plan"]["upcoming_key_sessions"]] == [
        "2026-12-15"
    ]

    weekly = await _invoke(server, scope="weekly", target_date=AS_OF.isoformat())
    assert len(weekly["plan"]["weekly_targets"]) == 10
    assert weekly["plan"]["upcoming_key_sessions"][0]["status"] == "planned"


@pytest.mark.asyncio
async def test_season_and_race_week_windows_anchor_to_as_of_and_event(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    race_id = await _create_goal(
        planning,
        event="Anchored spring race",
        goal_type="race",
        target_date=date(2027, 3, 15),
        distance_m=50000,
    )
    await _create_plan_with_weeks(
        planning,
        weeks=_consecutive_weeks(date(2026, 9, 7), 30),
        goal_ids=(race_id,),
    )

    season = await _invoke(server, scope="season", target_date=AS_OF.isoformat())
    season_weeks = [week["week_start"] for week in season["plan"]["weeks"]]
    assert season_weeks[0] == "2026-11-09"
    assert len(season_weeks) == 16
    assert season["plan"]["weeks_truncated"] is True

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat())
    race_weeks = [week["week_start"] for week in race["plan"]["weeks"]]
    assert race_weeks[0] == "2026-11-30"
    assert race_weeks[-1] == "2027-03-15"
    assert race["preparation"]["readiness"]["reason"] == "race_beyond_readiness_horizon"


@pytest.mark.asyncio
async def test_race_anchor_ignores_non_race_goal_target_date(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    volume_id = await _create_goal(
        planning,
        event="Volume goal with aspirational date",
        goal_type="volume",
        target_date=date(2027, 3, 15),
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=30000,
    )
    await _create_plan_with_weeks(
        planning,
        weeks=_consecutive_weeks(date(2026, 9, 7), 30),
    )

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat(), goal_id=volume_id)

    assert race["preparation"]["readiness"]["reason"] == "selected_goal_not_race"
    assert "selected_goal_not_race" in race["limitations"]
    # Anchored like a season window; the non-race target date is not an event.
    assert race["plan"]["weeks"][0]["week_start"] == "2026-11-09"
    assert race["plan"]["weeks"][-1]["week_start"] == "2027-02-22"


@pytest.mark.asyncio
async def test_week_window_fallback_uses_future_weeks_when_no_as_of_week_exists(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    await _create_plan_with_weeks(
        planning,
        weeks=_consecutive_weeks(date(2027, 6, 7), 20),
    )

    season = await _invoke(server, scope="season", target_date=AS_OF.isoformat())

    weeks = [week["week_start"] for week in season["plan"]["weeks"]]
    assert weeks[0] == "2027-06-07"
    assert len(weeks) == 16
    assert season["plan"]["weeks_truncated"] is True
    assert all(week > AS_OF.isoformat() for week in weeks)


@pytest.mark.asyncio
async def test_historical_target_date_does_not_use_current_readiness(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    race_id = await _create_goal(
        planning,
        event="Near race",
        goal_type="race",
        target_date=date(2027, 1, 9),
        distance_m=42000,
    )
    await _create_active_plan(planning, goal_ids=(race_id,))

    race = await _invoke(server, scope="race", target_date="2026-12-09")

    assert race["preparation"]["readiness"] == {
        "available": False,
        "reason": "historical_readiness_unavailable",
        "days_until_target": 31,
    }
    assert "historical_readiness_unavailable" in race["limitations"]
    assert race["plan"]["basis"] == "current_known_plan"
    assert race["plan"]["historical_date_requested"] is True


@pytest.mark.asyncio
async def test_adherence_failure_is_graceful(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, planning, adherence = _make_server(migrated_db)
    await _create_active_plan(planning, include_next_week=True)

    async def _fail(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("adherence exploded")

    monkeypatch.setattr(adherence, "get_plan_adherence", _fail)

    weekly = await _invoke(server, scope="weekly", target_date=AS_OF.isoformat())

    assert weekly["adherence"] == {"available": False, "reason": "adherence_unavailable"}
    assert "adherence_unavailable" in weekly["warnings"]
    assert "adherence" in weekly["missing"]
    assert weekly["plan"]["active_plan_id"] is not None


@pytest.mark.asyncio
async def test_race_goal_progress_not_queried_outside_race_scope(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    goal_id = await _create_goal(
        planning,
        event="Race goal",
        goal_type="race",
        target_date=AS_OF + timedelta(days=30),
        distance_m=42000,
    )

    async def _fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("race progress must not be queried outside race scope")

    monkeypatch.setattr(planning, "get_goal_progress", _fail)

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat(), goal_id=goal_id)

    assert daily["goals"]["selected"]["id"] == goal_id
    assert daily["goals"]["progress"] == []


@pytest.mark.asyncio
async def test_target_date_is_bounded(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning, _adherence = _make_server(migrated_db)
    tool = await _tool(server, "get_coaching_context")

    with pytest.raises(RuntimeError, match="within 3650 days"):
        await tool.run({"scope": "daily", "target_date": "2040-01-01"})


@pytest.mark.asyncio
async def test_invalid_inputs_and_historical_as_of_limitations(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning, _adherence = _make_server(migrated_db)
    tool = await _tool(server, "get_coaching_context")

    with pytest.raises(RuntimeError, match="scope must be one of"):
        await tool.run({"scope": "yearly"})

    with pytest.raises(RuntimeError, match="not found"):
        await tool.run({"scope": "race", "goal_id": 99999})

    historical = await _invoke(server, scope="daily", target_date="2026-12-09")
    assert "historical_as_of_limitations" in historical["limitations"]
    assert "historical_plan_state_unavailable" in historical["limitations"]

    future = await _invoke(server, scope="daily", target_date="2026-12-11")
    assert "future_target_date" in future["limitations"]


# ---------------------------------------------------------------------------
# Phase 1/2 corrective pass: composed quality evidence
# ---------------------------------------------------------------------------


async def _seed_wellness(repository: SQLiteRepository, days: Sequence[DailyWellness]) -> None:
    await repository.persist_page(
        raw_payloads=[],
        activities=[],
        wellness=list(days),
        streams={},
        cursor=None,
    )


async def _clean_dataset_attempt(
    repository: SQLiteRepository,
    dataset: str,
    *,
    start: date,
    end: date,
) -> None:
    attempt = await repository.start_dataset_attempt(
        dataset=dataset,
        request_kind="scheduled",
        requested_start=start,
        requested_end=end,
    )
    # Complete after the requested end so a virtual (possibly future) date is
    # still coherently fully observed. Completion timestamps drive coverage now.
    await repository.finish_dataset_attempt(
        attempt.id or 0,
        "clean",
        completed_at=datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_context_composes_compact_recovery_quality_and_data_quality(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence, _query = _make_controlled_server(migrated_db)
    await planning.update_athlete_profile(
        patch={
            "hrv_references": [
                {
                    "source": "manual",
                    "unit": "ms",
                    "measurement_type": "sdnn",
                    "reference_kind": "nightly",
                    "lower_bound": 50,
                    "upper_bound": 70,
                    "effective_date": (AS_OF - timedelta(days=1)).isoformat(),
                }
            ]
        }
    )
    await _clean_dataset_attempt(
        migrated_db, "wellness", start=AS_OF - timedelta(days=10), end=AS_OF
    )
    await _clean_dataset_attempt(
        migrated_db, "activities", start=AS_OF - timedelta(days=10), end=AS_OF
    )
    wellness = [
        DailyWellness(
            date=AS_OF - timedelta(days=offset),
            resting_hr=50 if offset == 0 else 51,
            hrv=80 if offset == 0 else 60,
            hrv_type="sdnn",
            sleep_duration=7.5 if offset == 0 else 7.8,
        )
        for offset in range(16)
    ]
    await _seed_wellness(migrated_db, wellness)

    payload = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())

    # Legacy recovery stays present and unchanged in shape.
    assert payload["recovery"]["schema_version"] == "3.0"
    assert "insufficient_data" in payload["recovery"]

    recovery_quality = payload["recovery_quality"]
    assert recovery_quality["schema_version"] == "1.0"
    assert recovery_quality["as_of"] == AS_OF.isoformat()
    assert recovery_quality["method"] == "mean_non_null_28d"
    hrv = recovery_quality["hrv"]
    assert hrv["value"] == 80
    assert hrv["metric_type"] == "sdnn"
    assert hrv["type_known"] is True
    assert hrv["baseline"]["sample_count"] == 15
    assert hrv["baseline"]["mean"] == pytest.approx(60.0)
    assert hrv["baseline"]["sufficient"] is True
    assert hrv["deviation"] == pytest.approx(20.0)
    assert hrv["reference"]["status"] == "above"
    assert hrv["reference"]["measurement_type"] == "sdnn"
    assert "metric_type" not in recovery_quality["resting_hr"]

    data_quality = payload["data_quality"]
    assert data_quality["schema_version"] == "3.0"
    assert data_quality["as_of"] == AS_OF.isoformat()
    assert data_quality["operational_metadata_is_current"] is True
    wellness_quality = data_quality["observations"]["wellness"]
    assert wellness_quality["freshness"] == "fresh"
    assert wellness_quality["age_days"] == 0
    assert wellness_quality["last_observed_date"] == AS_OF.isoformat()
    assert wellness_quality["observed_record_count"] == 16
    assert data_quality["operational"]["wellness"]["status"] == "clean"
    assert data_quality["operational"]["wellness"]["covered_through"] == AS_OF.isoformat()
    assert data_quality["observations"]["activities"]["freshness"] == "fresh"


@pytest.mark.asyncio
async def test_context_recovery_quality_reports_stale_sparse_and_missing_metrics(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning, _adherence, _query = _make_controlled_server(migrated_db)
    await _seed_wellness(
        migrated_db,
        [
            DailyWellness(
                date=AS_OF - timedelta(days=10),
                resting_hr=None,
                hrv=70,
                hrv_type="sdnn",
                sleep_duration=0.0,
            ),
            DailyWellness(
                date=AS_OF - timedelta(days=11),
                resting_hr=None,
                hrv=65,
                hrv_type="sdnn",
                sleep_duration=None,
            ),
        ],
    )

    payload = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    recovery_quality = payload["recovery_quality"]

    hrv = recovery_quality["hrv"]
    assert hrv["value"] == 70
    assert hrv["freshness"] == "stale"
    assert hrv["age_days"] == 10
    assert hrv["baseline"]["sample_count"] == 1
    assert hrv["baseline"]["sufficient"] is False
    assert hrv["reasons"] == ["insufficient_baseline"]

    # Missing metric stays null, never zero.
    resting_hr = recovery_quality["resting_hr"]
    assert resting_hr["value"] is None
    assert resting_hr["freshness"] == "missing"
    assert resting_hr["reasons"] == ["no_observations"]

    # An explicit zero observation is preserved as zero, not converted to null.
    sleep = recovery_quality["sleep"]
    assert sleep["value"] == 0.0
    assert sleep["age_days"] == 10


@pytest.mark.asyncio
async def test_context_recovery_quality_ignores_incompatible_hrv_reference(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence, _query = _make_controlled_server(migrated_db)
    await planning.update_athlete_profile(
        patch={
            "hrv_references": [
                {
                    "source": "manual",
                    "unit": "ms",
                    "measurement_type": "rmssd",
                    "reference_kind": "rolling_7d",
                    "lower_bound": 50,
                    "upper_bound": 70,
                    "effective_date": (AS_OF - timedelta(days=1)).isoformat(),
                },
                {
                    "source": "manual",
                    "unit": "ms",
                    "measurement_type": "sdnn",
                    "reference_kind": "nightly",
                    "lower_bound": 50,
                    "upper_bound": 70,
                    "effective_date": (AS_OF + timedelta(days=1)).isoformat(),
                },
                {
                    "source": "manual",
                    "unit": "bpm",
                    "measurement_type": "sdnn",
                    "reference_kind": "nightly",
                    "lower_bound": 50,
                    "upper_bound": 70,
                    "effective_date": (AS_OF - timedelta(days=1)).isoformat(),
                },
            ]
        }
    )
    await _seed_wellness(
        migrated_db,
        [
            DailyWellness(
                date=AS_OF - timedelta(days=offset),
                hrv=60,
                hrv_type="sdnn",
            )
            for offset in range(16)
        ],
    )

    payload = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())

    hrv = payload["recovery_quality"]["hrv"]
    assert hrv["type_known"] is True
    assert hrv["metric_type"] == "sdnn"
    assert "reference" not in hrv


@pytest.mark.asyncio
async def test_context_data_quality_reports_incomplete_activity_coverage(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning, _adherence, _query = _make_controlled_server(migrated_db)
    await _clean_dataset_attempt(
        migrated_db,
        "activities",
        start=AS_OF - timedelta(days=30),
        end=AS_OF - timedelta(days=5),
    )

    payload = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    data_quality = payload["data_quality"]

    assert data_quality["operational"]["activities"]["status"] == "clean"
    assert (
        data_quality["operational"]["activities"]["covered_through"]
        == (AS_OF - timedelta(days=5)).isoformat()
    )
    activity_observation = data_quality["observations"]["activities"]
    assert activity_observation["freshness"] == "stale"
    assert activity_observation["age_days"] is None
    assert "coverage_does_not_reach_as_of" in activity_observation["warnings"]

    # No wellness attempt metadata: sync state is unknown, not an invented clean.
    assert data_quality["operational"]["wellness"]["status"] == "unknown"
    assert data_quality["operational"]["wellness"]["covered_through"] is None


# ---------------------------------------------------------------------------
# Phase 1/2 corrective pass: race readiness applicability
# ---------------------------------------------------------------------------


async def _insert_runs(
    repository: SQLiteRepository, runs: Sequence[tuple[str, float, float]]
) -> None:
    await _insert_activities(
        repository,
        tuple(
            (
                index,
                "intervals",
                external_id,
                "Run",
                start_time,
                2400,
                distance,
                elevation,
            )
            for index, (external_id, start_time, distance, elevation) in enumerate(runs, start=1)
        ),
    )


@pytest.mark.asyncio
async def test_race_readiness_withheld_when_elevation_unknown(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence, _query = _make_controlled_server(migrated_db)
    race_id = await _create_goal(
        planning,
        event="Unknown elevation race",
        goal_type="race",
        target_date=AS_OF + timedelta(days=30),
        distance_m=42000,
    )
    # Record terrain separately; ascent stays unknown on purpose.
    await planning.update_goal_typed(race_id, patch={"terrain": "trail"})

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat())

    readiness = race["preparation"]["readiness"]
    assert readiness["available"] is False
    assert readiness["reason"] == "race_elevation_missing"
    assert readiness["applicability"]["method_applicable"] is True
    assert "elevation_unknown" in readiness["applicability"]["caveats"]
    assert "race_elevation_missing" in race["limitations"]
    assert "probability_lower_percent" not in readiness
    assert "probability_upper_percent" not in readiness


@pytest.mark.asyncio
async def test_race_readiness_applies_explicit_zero_elevation_as_flat(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence, _query = _make_controlled_server(migrated_db)
    await _insert_runs(
        migrated_db,
        [
            ("run-1", (AS_OF - timedelta(days=10)).isoformat() + "T06:00:00+00:00", 10000.0, 50.0),
            ("run-2", (AS_OF - timedelta(days=20)).isoformat() + "T06:00:00+00:00", 15000.0, 80.0),
            ("run-3", (AS_OF - timedelta(days=30)).isoformat() + "T06:00:00+00:00", 12000.0, 60.0),
        ],
    )
    race_id = await _create_goal(
        planning,
        event="Flat explicit race",
        goal_type="race",
        target_date=AS_OF + timedelta(days=30),
        distance_m=42000,
    )
    await planning.update_goal_typed(race_id, patch={"terrain": "trail", "category": "running"})
    # Explicitly zero elevation, distinct from unknown.
    await planning.update_goal_typed(race_id, patch={"ascent_m": 0})

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat())

    assert race["goals"]["selected"]["ascent_m"] == 0.0
    readiness = race["preparation"]["readiness"]
    assert readiness["available"] is True
    assert readiness["method"] == "trail_readiness_v1_90d_non_calibrated"
    assert readiness["elevation_ratio"] == 1.0
    assert readiness["score_semantics"] == "heuristic_evidence_not_probability"
    assert "probability_lower_percent" not in readiness
    assert "probability_upper_percent" not in readiness


@pytest.mark.asyncio
async def test_race_readiness_withheld_for_non_trail_terrain(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence, _query = _make_controlled_server(migrated_db)
    race_id = await _create_goal(
        planning,
        event="Road race",
        goal_type="race",
        target_date=AS_OF + timedelta(days=30),
        distance_m=42000,
    )
    await planning.update_goal_typed(race_id, patch={"terrain": "road", "ascent_m": 300})

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat())

    readiness = race["preparation"]["readiness"]
    assert readiness["available"] is False
    assert readiness["reason"] == "race_terrain_inapplicable"
    assert readiness["applicability"]["method_applicable"] is False
    assert "terrain_not_trail" in readiness["applicability"]["caveats"]
    assert "race_terrain_inapplicable" in race["limitations"]


@pytest.mark.asyncio
async def test_race_readiness_qualified_when_terrain_unspecified(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence, _query = _make_controlled_server(migrated_db)
    await _insert_runs(
        migrated_db,
        [
            ("run-1", (AS_OF - timedelta(days=10)).isoformat() + "T06:00:00+00:00", 10000.0, 300.0),
            ("run-2", (AS_OF - timedelta(days=20)).isoformat() + "T06:00:00+00:00", 15000.0, 400.0),
            ("run-3", (AS_OF - timedelta(days=30)).isoformat() + "T06:00:00+00:00", 12000.0, 350.0),
        ],
    )
    race_id = await _create_goal(
        planning,
        event="Unspecified terrain race",
        goal_type="race",
        target_date=AS_OF + timedelta(days=30),
        distance_m=42000,
    )
    await planning.update_goal_typed(
        race_id,
        patch={"terrain": None, "ascent_m": 1500, "category": "running"},
    )

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat())

    readiness = race["preparation"]["readiness"]
    assert readiness["available"] is True
    assert readiness["applicability"]["method_applicable"] is True
    assert readiness["applicability"]["caveats"] == ["terrain_unspecified"]
    assert "race_terrain_unspecified" in race["limitations"]
    assert "probability_lower_percent" not in readiness
    assert "probability_upper_percent" not in readiness


@pytest.mark.asyncio
async def test_race_readiness_qualifies_mixed_trail_and_road_terrain(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence, _query = _make_controlled_server(migrated_db)
    await _insert_runs(
        migrated_db,
        [
            ("run-1", (AS_OF - timedelta(days=10)).isoformat() + "T06:00:00+00:00", 10000.0, 300.0),
            ("run-2", (AS_OF - timedelta(days=20)).isoformat() + "T06:00:00+00:00", 15000.0, 400.0),
            ("run-3", (AS_OF - timedelta(days=30)).isoformat() + "T06:00:00+00:00", 12000.0, 350.0),
        ],
    )
    race_id = await _create_goal(
        planning,
        event="Mixed surface race",
        goal_type="race",
        target_date=AS_OF + timedelta(days=30),
        distance_m=42000,
    )
    await planning.update_goal_typed(
        race_id,
        patch={"terrain": "trail/road", "ascent_m": 1500, "category": "running"},
    )

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat())

    readiness = race["preparation"]["readiness"]
    assert readiness["available"] is True
    assert readiness["applicability"]["method_applicable"] is True
    assert readiness["applicability"]["caveats"] == ["terrain_mixed"]
    assert "race_terrain_mixed" in race["limitations"]


@pytest.mark.asyncio
async def test_race_readiness_withheld_for_non_running_category(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence, _query = _make_controlled_server(migrated_db)
    race_id = await _create_goal(
        planning,
        event="Trail ride race",
        goal_type="race",
        target_date=AS_OF + timedelta(days=30),
        distance_m=42000,
    )
    await planning.update_goal_typed(
        race_id,
        patch={"terrain": "trail", "ascent_m": 800, "category": "cycling"},
    )

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat())

    readiness = race["preparation"]["readiness"]
    assert readiness["available"] is False
    assert readiness["reason"] == "race_category_inapplicable"
    assert readiness["applicability"]["method_applicable"] is False
    assert readiness["applicability"]["caveats"] == ["sport_category_not_running"]
    assert "race_category_inapplicable" in race["limitations"]


@pytest.mark.asyncio
async def test_race_readiness_qualifies_unspecified_sport_category(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence, _query = _make_controlled_server(migrated_db)
    await _insert_runs(
        migrated_db,
        [
            ("run-1", (AS_OF - timedelta(days=10)).isoformat() + "T06:00:00+00:00", 10000.0, 300.0),
            ("run-2", (AS_OF - timedelta(days=20)).isoformat() + "T06:00:00+00:00", 15000.0, 400.0),
            ("run-3", (AS_OF - timedelta(days=30)).isoformat() + "T06:00:00+00:00", 12000.0, 350.0),
        ],
    )
    race_id = await _create_goal(
        planning,
        event="Unknown sport race",
        goal_type="race",
        target_date=AS_OF + timedelta(days=30),
        distance_m=42000,
    )
    await planning.update_goal_typed(race_id, patch={"terrain": "trail", "ascent_m": 1500})

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat())

    readiness = race["preparation"]["readiness"]
    assert readiness["available"] is True
    assert readiness["applicability"]["method_applicable"] is True
    assert "sport_category_unspecified" in readiness["applicability"]["caveats"]
    assert "race_sport_category_unspecified" in race["limitations"]


@pytest.mark.asyncio
async def test_context_quality_sections_degrade_to_null_on_data_errors(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, _planning, _adherence, query = _make_controlled_server(migrated_db)

    async def _fail(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("quality data invalid")

    monkeypatch.setattr(query, "recovery_quality", _fail)
    monkeypatch.setattr(query, "data_quality", _fail)

    payload = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())

    assert payload["recovery_quality"] is None
    assert payload["data_quality"] is None
    assert "recovery_quality" in payload["missing"]
    assert "data_quality" in payload["missing"]
    assert "recovery_quality_unavailable" in payload["warnings"]
    assert "data_quality_unavailable" in payload["warnings"]
    # Legacy recovery remains available rather than failing the whole call.
    assert payload["recovery"]["schema_version"] == "3.0"


@pytest.mark.asyncio
async def test_context_quality_sections_do_not_swallow_programming_errors(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, _planning, _adherence, query = _make_controlled_server(migrated_db)

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("unexpected quality bug")

    monkeypatch.setattr(query, "recovery_quality", _boom)

    with pytest.raises(RuntimeError, match="unexpected quality bug"):
        await _invoke(server, scope="daily", target_date=AS_OF.isoformat())


# ---------------------------------------------------------------------------
# Phase 1/2 corrective pass: truthful truncation, goal progress, feedback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upcoming_races_are_queried_independently_sorted_and_truncated(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    # Push race goals beyond the mixed active-goal page (ordered by ID).
    for index in range(20):
        await _create_goal(
            planning,
            event=f"Volume {index}",
            goal_type="volume",
            metric="run_distance",
            unit="m",
            period="calendar_week",
            target_min=30000,
        )
    offsets = [11, 1, 6, 3, 9, 2, 8, 4, 10, 5, 7]
    for index, offset in enumerate(offsets):
        await _create_goal(
            planning,
            event=f"Race {index}",
            goal_type="race",
            target_date=AS_OF + timedelta(days=offset),
            distance_m=10000,
        )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())

    # The mixed active page is truncated truthfully, and all race goals are
    # found even though they sort after the first 21 active goals by ID.
    assert daily["goals"]["active_truncated"] is True
    assert len(daily["goals"]["upcoming_races"]) == 10
    assert daily["goals"]["upcoming_races_truncated"] is True
    expected = [(AS_OF + timedelta(days=offset)).isoformat() for offset in range(1, 11)]
    assert [race["target_date"] for race in daily["goals"]["upcoming_races"]] == expected


@pytest.mark.asyncio
async def test_constraint_and_feeling_truncation_flags_are_truthful(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    for index in range(21):
        await planning.create_training_constraint(
            constraint_type="other",
            start_date=AS_OF - timedelta(days=1),
            end_date=AS_OF + timedelta(days=1),
            notes=f"constraint-{index}",
        )
    for index in range(8):
        await planning.record_subjective_feeling(
            energy=3,
            note=f"feeling-{index}",
        )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())

    assert daily["athlete"]["constraints_truncated"] is True
    assert len(daily["athlete"]["active_constraints"]) == 20
    assert daily["subjective_feedback"]["recent_truncated"] is True
    assert len(daily["subjective_feedback"]["recent"]) == 7


@pytest.mark.asyncio
async def test_profile_availability_truncation_flag_is_truthful(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    await planning.update_athlete_profile(
        patch={
            "availability": [
                {"day": day, "min_duration_s": 1800, "max_duration_s": 3600}
                for day in [*days, "monday"]
            ]
        }
    )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    profile = daily["athlete"]["profile"]

    assert len(profile["availability"]) == 7
    assert profile["availability_truncated"] is True


@pytest.mark.asyncio
async def test_goal_progress_included_for_volume_and_consistency_with_qualifiers(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    await _create_goal(
        planning,
        event="Current volume",
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=30000,
    )
    await _create_goal(
        planning,
        event="Current consistency",
        goal_type="consistency",
        metric="run_session_count",
        unit="count",
        period="calendar_week",
        target_min=3,
    )
    await _create_goal(
        planning,
        event="Future block",
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="once",
        target_min=10000,
        target_date=AS_OF + timedelta(days=20),
        effective_start=AS_OF + timedelta(days=10),
    )
    await _create_goal(
        planning,
        event="Expired block",
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="once",
        target_min=10000,
        target_date=AS_OF - timedelta(days=2),
        effective_start=AS_OF - timedelta(days=20),
    )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    progress = {entry["event"]: entry for entry in daily["goals"]["progress"]}

    assert daily["goals"]["progress_truncated"] is False
    assert set(progress) == {
        "Current volume",
        "Current consistency",
        "Future block",
        "Expired block",
    }

    current = progress["Current volume"]
    assert current["applicability"] == "current"
    assert current["effective_start"] is None
    for key in ("status", "covered_days", "total_days"):
        assert key in current["progress"]["coverage"]
    assert "reasons" in current["progress"]

    consistency = progress["Current consistency"]
    assert consistency["applicability"] == "current"
    assert consistency["metric"] == "run_session_count"

    future = progress["Future block"]
    assert future["applicability"] == "future"
    assert future["effective_start"] == (AS_OF + timedelta(days=10)).isoformat()
    assert future["progress"]["progress_status"] == "not_started"

    expired = progress["Expired block"]
    assert expired["applicability"] == "expired"
    assert expired["target_date"] == (AS_OF - timedelta(days=2)).isoformat()
    assert "coverage" in expired["progress"]

    # Effective start and classification are present on ordinary goal records.
    active = {goal["event"]: goal for goal in daily["goals"]["active"]}
    assert active["Future block"]["effective_start"] == (AS_OF + timedelta(days=10)).isoformat()
    assert active["Current volume"]["applicability"] == "current"
    assert active["Future block"]["applicability"] == "future"
    assert active["Expired block"]["applicability"] == "expired"

    weekly = await _invoke(server, scope="weekly", target_date=AS_OF.isoformat())
    assert len(weekly["goals"]["progress"]) == 4
    season = await _invoke(server, scope="season", target_date=AS_OF.isoformat())
    assert "progress" not in season["goals"]


@pytest.mark.asyncio
async def test_activity_feedback_is_bounded_and_serialized_without_raw_streams(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning, _adherence = _make_server(migrated_db)
    await _insert_activities(
        migrated_db,
        tuple(
            (
                index,
                "garmin",
                f"feedback-{index}",
                "Run",
                f"2026-12-{index:02d}T06:00:00+00:00",
                2400,
                8000.0,
                50.0,
            )
            for index in range(1, 7)
        ),
    )
    for index in range(1, 7):
        created = datetime(2026, 12, index, 7, tzinfo=UTC)
        await migrated_db.save_activity_feedback(
            ActivityFeedback(
                activity_source="garmin",
                external_activity_id=f"feedback-{index}",
                session_rpe=index,
                perceived_difficulty=3,
                enjoyment=4,
                discomfort_notes=f"discomfort-{index}",
                notes=f"note-{index}",
                created_at=created,
                updated_at=created,
            )
        )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    recent = daily["activity_feedback"]["recent"]

    assert len(recent) == 5
    assert daily["activity_feedback"]["recent_truncated"] is True
    assert {entry["session_rpe"] for entry in recent} == {2, 3, 4, 5, 6}
    for entry in recent:
        assert entry["recorded_activity_found"] is True
        assert entry["is_untracked"] is False
        assert "provider_perceived_effort" not in entry
        assert entry["discomfort_notes"].startswith("discomfort-")
        assert entry["notes"].startswith("note-")
    serialized = repr(daily["activity_feedback"])
    for forbidden in ("stream", "gpx", "route"):
        assert forbidden not in serialized


@pytest.mark.asyncio
async def test_activity_feedback_respects_as_of_and_reports_missing_service(
    migrated_db: SQLiteRepository,
) -> None:
    await _insert_activities(
        migrated_db,
        (
            (1, "intervals", "fb-before", "Run", "2026-12-05T06:00:00+00:00", 2400, 8000.0, 50.0),
            (2, "intervals", "fb-after", "Run", "2026-12-12T06:00:00+00:00", 2400, 8000.0, 50.0),
        ),
    )
    await migrated_db.save_activity_feedback(
        ActivityFeedback(
            activity_source="intervals",
            external_activity_id="fb-before",
            session_rpe=4,
            notes="before as_of",
            created_at=datetime(2026, 12, 5, tzinfo=UTC),
            updated_at=datetime(2026, 12, 5, tzinfo=UTC),
        )
    )
    await migrated_db.save_activity_feedback(
        ActivityFeedback(
            activity_source="intervals",
            external_activity_id="fb-after",
            session_rpe=8,
            notes="after as_of",
            created_at=datetime(2026, 12, 12, tzinfo=UTC),
            updated_at=datetime(2026, 12, 12, tzinfo=UTC),
        )
    )
    server, _planning, _adherence = _make_server(migrated_db)

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    recent = daily["activity_feedback"]["recent"]

    assert [entry["external_activity_id"] for entry in recent] == ["fb-before"]
    assert recent[0]["session_rpe"] == 4
    assert recent[0]["created_at"].startswith("2026-12-05")
    assert daily["activity_feedback"]["recent_truncated"] is False

    # A missing feedback service is explicit, not indistinguishable from "no records".
    no_feedback_server, _p, _a = _make_server(migrated_db, with_feedback=False)
    no_feedback = await _invoke(no_feedback_server, scope="daily", target_date=AS_OF.isoformat())
    assert no_feedback["activity_feedback"]["recent"] == []
    assert "activity_feedback" in no_feedback["missing"]
    assert "activity_feedback_unavailable" in no_feedback["warnings"]


@pytest.mark.asyncio
async def test_upcoming_races_ignore_more_than_500_earlier_goals_and_reversed_ids(
    migrated_db: SQLiteRepository,
) -> None:
    # 501 past race goals with earlier IDs must not be scanned or selected.
    past_date = (AS_OF - timedelta(days=1)).isoformat()
    await migrated_db._db.executemany(
        "INSERT INTO goals (id, event, target_date, status, created_at, updated_at, goal_type) "
        "VALUES (?, ?, ?, 'active', '2026-01-01T00:00:00+00:00', "
        "'2026-01-01T00:00:00+00:00', 'race')",
        [(index, f"Past race {index}", past_date) for index in range(1, 502)],
    )
    await migrated_db._db.commit()

    server, planning, _adherence = _make_server(migrated_db)
    # IDs increase while target dates decrease: ID order is the reverse of date order.
    for offset in (30, 20, 10):
        await _create_goal(
            planning,
            event=f"Upcoming {offset}",
            goal_type="race",
            target_date=AS_OF + timedelta(days=offset),
            distance_m=10000,
        )

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat())

    expected = [(AS_OF + timedelta(days=offset)).isoformat() for offset in (10, 20, 30)]
    assert [entry["target_date"] for entry in race["goals"]["upcoming_races"]] == expected
    assert race["goals"]["upcoming_races_truncated"] is False
    # The earliest race by date is selected even though it has the highest ID.
    assert race["goals"]["selected"]["event"] == "Upcoming 10"
    assert race["goals"]["selected"]["id"] == 504


@pytest.mark.asyncio
async def test_upcoming_races_exact_limit_truncation(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    for offset in range(1, 11):
        await _create_goal(
            planning,
            event=f"Exact race {offset}",
            goal_type="race",
            target_date=AS_OF + timedelta(days=offset),
            distance_m=10000,
        )

    exact = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    assert len(exact["goals"]["upcoming_races"]) == 10
    assert exact["goals"]["upcoming_races_truncated"] is False

    await _create_goal(
        planning,
        event="Exact race 11",
        goal_type="race",
        target_date=AS_OF + timedelta(days=11),
        distance_m=10000,
    )
    over = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    assert len(over["goals"]["upcoming_races"]) == 10
    assert over["goals"]["upcoming_races_truncated"] is True
    assert [entry["target_date"] for entry in over["goals"]["upcoming_races"]] == [
        (AS_OF + timedelta(days=offset)).isoformat() for offset in range(1, 11)
    ]


@pytest.mark.asyncio
async def test_current_measurable_goals_are_prioritized_over_future_and_expired(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(context_module, "MAX_GOAL_PROGRESS", 2)
    server, planning, _adherence = _make_server(migrated_db)
    await _create_goal(
        planning,
        event="Expired block",
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="once",
        target_min=1000,
        target_date=AS_OF - timedelta(days=2),
        effective_start=AS_OF - timedelta(days=20),
    )
    await _create_goal(
        planning,
        event="Future block",
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="once",
        target_min=1000,
        target_date=AS_OF + timedelta(days=20),
        effective_start=AS_OF + timedelta(days=10),
    )
    await _create_goal(
        planning,
        event="Current week",
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=3000,
    )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    events = [entry["event"] for entry in daily["goals"]["progress"]]

    assert events == ["Current week", "Future block"]
    assert daily["goals"]["progress_truncated"] is True


@pytest.mark.asyncio
async def test_race_readiness_qualifies_unrecognized_terrain(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence, _query = _make_controlled_server(migrated_db)
    await _insert_runs(
        migrated_db,
        [
            ("run-1", (AS_OF - timedelta(days=10)).isoformat() + "T06:00:00+00:00", 10000.0, 300.0),
            ("run-2", (AS_OF - timedelta(days=20)).isoformat() + "T06:00:00+00:00", 15000.0, 400.0),
            ("run-3", (AS_OF - timedelta(days=30)).isoformat() + "T06:00:00+00:00", 12000.0, 350.0),
        ],
    )
    race_id = await _create_goal(
        planning,
        event="Unrecognized surface race",
        goal_type="race",
        target_date=AS_OF + timedelta(days=30),
        distance_m=42000,
    )
    await planning.update_goal_typed(
        race_id,
        patch={"terrain": "forest", "ascent_m": 1500, "category": "running"},
    )

    race = await _invoke(server, scope="race", target_date=AS_OF.isoformat())
    readiness = race["preparation"]["readiness"]

    assert readiness["available"] is True
    assert readiness["applicability"]["method_applicable"] is True
    assert "terrain_unrecognized" in readiness["applicability"]["caveats"]
    assert "race_terrain_unrecognized" in race["limitations"]


@pytest.mark.asyncio
async def test_goal_progress_reflects_realistic_provider_coverage(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    await _clean_dataset_attempt(
        migrated_db, "activities", start=AS_OF - timedelta(days=10), end=AS_OF
    )
    await _insert_activities(
        migrated_db,
        (
            (
                1,
                "intervals",
                "coverage-1",
                "Run",
                (AS_OF - timedelta(days=7)).isoformat() + "T06:00:00+00:00",
                2400,
                6000.0,
                40.0,
            ),
            (
                2,
                "intervals",
                "coverage-2",
                "Run",
                (AS_OF - timedelta(days=2)).isoformat() + "T06:00:00+00:00",
                2400,
                2000.0,
                20.0,
            ),
        ),
    )
    await _create_goal(
        planning,
        event="Completed block",
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="once",
        target_min=5000,
        target_date=AS_OF - timedelta(days=3),
        effective_start=AS_OF - timedelta(days=10),
    )
    await _create_goal(
        planning,
        event="Week volume",
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=5000,
    )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    progress = {entry["event"]: entry["progress"] for entry in daily["goals"]["progress"]}

    completed = progress["Completed block"]
    assert completed["progress_status"] == "period_complete"
    assert completed["coverage"] == {
        "status": "complete",
        "covered_days": 8,
        "total_days": 8,
    }
    assert completed["actual"] == 6000.0
    assert completed["target_met"] is True

    week = progress["Week volume"]
    assert week["coverage"] == {
        "status": "complete",
        "covered_days": 4,
        "total_days": 4,
    }
    assert week["actual"] == 2000.0
    assert week["target_met"] is None
    assert week["progress_status"] == "in_progress"


@pytest.mark.asyncio
async def test_feedback_recency_prioritizes_activity_occurrence_over_entry_time(
    migrated_db: SQLiteRepository,
) -> None:
    """Newer retrospective notes about old runs must not displace yesterday's."""
    await _insert_activities(
        migrated_db,
        (
            (
                1,
                "intervals",
                "recent-yesterday",
                "Run",
                "2026-12-09T06:00:00+00:00",
                2400,
                8000.0,
                50.0,
            ),
            (2, "intervals", "old-1", "Run", "2026-10-01T06:00:00+00:00", 2400, 8000.0, 50.0),
            (3, "intervals", "old-2", "Run", "2026-10-02T06:00:00+00:00", 2400, 8000.0, 50.0),
            (4, "intervals", "old-3", "Run", "2026-10-03T06:00:00+00:00", 2400, 8000.0, 50.0),
            (5, "intervals", "old-4", "Run", "2026-10-04T06:00:00+00:00", 2400, 8000.0, 50.0),
            (6, "intervals", "old-5", "Run", "2026-10-05T06:00:00+00:00", 2400, 8000.0, 50.0),
        ),
    )
    yesterday_feedback = await migrated_db.save_activity_feedback(
        ActivityFeedback(
            activity_source="intervals",
            external_activity_id="recent-yesterday",
            session_rpe=9,
            notes="yesterday hard effort",
            created_at=datetime(2026, 12, 9, 20, tzinfo=UTC),
            updated_at=datetime(2026, 12, 9, 20, tzinfo=UTC),
        )
    )
    old_feedback_ids = []
    for index, external_id in enumerate(("old-1", "old-2", "old-3", "old-4", "old-5"), start=1):
        created = datetime(2026, 12, 9, 21, index, tzinfo=UTC)
        view = await migrated_db.save_activity_feedback(
            ActivityFeedback(
                activity_source="intervals",
                external_activity_id=external_id,
                session_rpe=2,
                notes=f"retrospective soreness {external_id}",
                created_at=created,
                updated_at=created,
            )
        )
        old_feedback_ids.append(view.feedback.id)

    server, _planning, _adherence = _make_server(migrated_db)
    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    recent = daily["activity_feedback"]["recent"]

    assert len(recent) == 5
    assert daily["activity_feedback"]["recent_truncated"] is True
    # Yesterday's high-RPE feedback ranks first even though all five old notes
    # were entered later.
    assert recent[0]["external_activity_id"] == "recent-yesterday"
    assert recent[0]["id"] == yesterday_feedback.feedback.id
    assert recent[0]["session_rpe"] == 9
    assert recent[0]["occurrence_date"] == "2026-12-09"
    assert recent[0]["occurrence_basis"] == "recorded_activity"
    for entry in recent[1:]:
        assert entry["external_activity_id"] in {"old-1", "old-2", "old-3", "old-4", "old-5"}
        assert entry["occurrence_date"] is None
        assert entry["occurrence_basis"] == "activity_outside_recent_window"
        assert entry["created_at"] > recent[0]["created_at"]
    assert old_feedback_ids


@pytest.mark.asyncio
async def test_feedback_occurrence_uses_planned_schedule_and_labels_undated(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    await _create_plan_with_weeks(
        planning,
        weeks=[
            {
                "week_start": WEEK_START.isoformat(),
                "purpose": "build",
                "workouts": [
                    {
                        "scheduled_date": AS_OF.isoformat(),
                        "sport": "running",
                        "workout_type": "easy",
                        "distance_min_m": 8000,
                    },
                    {
                        "sport": "strength",
                        "workout_type": "strength",
                        "flexible": True,
                        "duration_min_s": 1800,
                    },
                ],
            }
        ],
    )
    workouts = await planning.get_planned_workouts(
        start=WEEK_START, end=WEEK_START + timedelta(days=6)
    )
    dated = next(workout for workout in workouts if workout.scheduled_date is not None)
    undated = next(workout for workout in workouts if workout.scheduled_date is None)
    assert dated.id is not None
    assert undated.id is not None and undated.flexible is True

    await migrated_db.save_activity_feedback(
        ActivityFeedback(
            is_untracked=True,
            planned_workout_id=dated.id,
            session_rpe=7,
            created_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
            updated_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
        )
    )
    await migrated_db.save_activity_feedback(
        ActivityFeedback(
            is_untracked=True,
            planned_workout_id=undated.id,
            session_rpe=5,
            created_at=datetime(2026, 12, 9, 19, tzinfo=UTC),
            updated_at=datetime(2026, 12, 9, 19, tzinfo=UTC),
        )
    )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    recent = daily["activity_feedback"]["recent"]
    by_workout = {entry["planned_workout_id"]: entry for entry in recent}

    assert by_workout[dated.id]["occurrence_date"] == AS_OF.isoformat()
    assert by_workout[dated.id]["occurrence_basis"] == "planned_workout_scheduled"
    assert by_workout[dated.id]["is_untracked"] is True
    assert by_workout[undated.id]["occurrence_date"] is None
    assert by_workout[undated.id]["occurrence_basis"] == "flexible_undated_workout"
    # The scheduled session outranks the undated one despite older entry time.
    assert recent[0]["planned_workout_id"] == dated.id


@pytest.mark.asyncio
async def test_feedback_missing_links_are_identified_explicitly(
    migrated_db: SQLiteRepository,
) -> None:
    await _insert_activities(
        migrated_db,
        ((1, "intervals", "recent-run", "Run", "2026-12-09T06:00:00+00:00", 2400, 8000.0, 50.0),),
    )
    await migrated_db.save_activity_feedback(
        ActivityFeedback(
            activity_source="intervals",
            external_activity_id="recent-run",
            session_rpe=8,
            created_at=datetime(2026, 12, 9, 20, tzinfo=UTC),
            updated_at=datetime(2026, 12, 9, 20, tzinfo=UTC),
        )
    )
    # A feedback record that outlived a reimport: the activity row is gone.
    await migrated_db.save_activity_feedback(
        ActivityFeedback(
            activity_source="intervals",
            external_activity_id="deleted-run",
            session_rpe=4,
            created_at=datetime(2026, 12, 9, 21, tzinfo=UTC),
            updated_at=datetime(2026, 12, 9, 21, tzinfo=UTC),
        )
    )
    # An untracked record whose planned workout row was removed; the domain
    # disallows this through the service, so insert it directly.
    await migrated_db._db.execute(
        "INSERT INTO activity_feedback (activity_source, external_activity_id, "
        "planned_workout_id, is_untracked, session_rpe, notes, created_at, updated_at) "
        "VALUES (NULL, NULL, ?, 1, ?, ?, ?, ?)",
        (
            9999,
            6,
            "orphaned planned workout",
            "2026-12-09T22:00:00+00:00",
            "2026-12-09T22:00:00+00:00",
        ),
    )
    await migrated_db._db.commit()

    server, _planning, _adherence = _make_server(migrated_db)
    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    recent = daily["activity_feedback"]["recent"]
    by_identity = {
        (entry["external_activity_id"], entry["planned_workout_id"]): entry for entry in recent
    }

    tracked = by_identity[("recent-run", None)]
    assert tracked["occurrence_basis"] == "recorded_activity"
    assert tracked["occurrence_date"] == "2026-12-09"

    deleted = by_identity[("deleted-run", None)]
    assert deleted["recorded_activity_found"] is False
    assert deleted["occurrence_basis"] == "activity_missing"
    assert deleted["occurrence_date"] is None

    orphaned = by_identity[(None, 9999)]
    assert orphaned["planned_workout_found"] is False
    assert orphaned["occurrence_basis"] == "planned_workout_missing"
    assert orphaned["occurrence_date"] is None

    # Missing links never displace feedback about an actual recent activity.
    assert recent[0]["external_activity_id"] == "recent-run"


@pytest.mark.asyncio
async def test_feedback_cutoff_and_occurrence_use_athlete_local_day(
    migrated_db: SQLiteRepository,
) -> None:
    """The as-of cutoff is the athlete-local end of day, not UTC midnight."""
    tz = ZoneInfo("Pacific/Auckland")
    await _insert_activities(
        migrated_db,
        ((1, "intervals", "local-run", "Run", "2026-12-09T20:00:00+00:00", 2400, 8000.0, 50.0),),
    )
    # 23:00 athlete-local on the as-of day: inside the cutoff.
    await migrated_db.save_activity_feedback(
        ActivityFeedback(
            activity_source="intervals",
            external_activity_id="local-run",
            session_rpe=6,
            created_at=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
            updated_at=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
        )
    )
    # 01:00 athlete-local on the next day: after the local end of as_of even
    # though it is still 2026-12-10 in UTC.
    await migrated_db.save_activity_feedback(
        ActivityFeedback(
            activity_source="intervals",
            external_activity_id="after-local-midnight",
            session_rpe=9,
            created_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
            updated_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        )
    )

    server, _planning, _adherence = _make_server(migrated_db, tz=tz)
    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    recent = daily["activity_feedback"]["recent"]

    assert [entry["external_activity_id"] for entry in recent] == ["local-run"]
    # 2026-12-09T20:00Z is 2026-12-10 09:00 NZDT.
    assert recent[0]["occurrence_date"] == AS_OF.isoformat()
    assert recent[0]["occurrence_basis"] == "recorded_activity"
    assert daily["activity_feedback"]["recent_truncated"] is False


async def _insert_raw_feedback_rows(
    repository: SQLiteRepository,
    *,
    count: int,
    created_at: str,
    start: int = 0,
) -> None:
    for index in range(start, start + count):
        await repository._db.execute(
            "INSERT INTO activity_feedback (activity_source, external_activity_id, "
            "planned_workout_id, is_untracked, session_rpe, notes, created_at, updated_at) "
            "VALUES ('intervals', ?, NULL, 0, 5, NULL, ?, ?)",
            (f"scan-{index}", created_at, created_at),
        )
    await repository._db.commit()


@pytest.mark.asyncio
async def test_feedback_scan_truncation_reflects_an_extra_row_probe(
    migrated_db: SQLiteRepository,
) -> None:
    """Exactly the scan cap is complete; one extra row is a truthful warning."""
    server, _planning, _adherence = _make_server(migrated_db)
    created = "2026-12-09T06:00:00+00:00"
    await _insert_raw_feedback_rows(
        migrated_db, count=context_module._MAX_FEEDBACK_SCAN, created_at=created
    )

    at_cap = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    assert at_cap["activity_feedback"]["recent_truncated"] is True
    assert "activity_feedback_scan_truncated" not in at_cap["warnings"]

    await _insert_raw_feedback_rows(
        migrated_db, count=1, created_at=created, start=context_module._MAX_FEEDBACK_SCAN
    )
    past_cap = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    assert "activity_feedback_scan_truncated" in past_cap["warnings"]


@pytest.mark.asyncio
async def test_feedback_linked_to_historical_workout_uses_scheduled_date(
    migrated_db: SQLiteRepository,
) -> None:
    """An untracked link outside the active plan is read by id for its date."""
    server, planning, _adherence = _make_server(migrated_db)
    historical_start = date(2026, 11, 16)
    draft = await planning.create_training_plan_v2(
        title="Historical block",
        goal_ids=(),
        weeks=[
            {
                "week_start": historical_start.isoformat(),
                "purpose": "history",
                "workouts": [
                    {
                        "scheduled_date": "2026-11-20",
                        "sport": "running",
                        "workout_type": "easy",
                        "distance_min_m": 8000,
                    }
                ],
            }
        ],
    )
    assert draft.id is not None
    historical_workouts = await planning.get_planned_workouts(
        start=historical_start,
        end=historical_start + timedelta(days=6),
        plan_id=draft.id,
    )
    historical_workout = historical_workouts[0]
    assert historical_workout.id is not None

    await _create_active_plan(planning)
    await migrated_db.save_activity_feedback(
        ActivityFeedback(
            is_untracked=True,
            planned_workout_id=historical_workout.id,
            session_rpe=5,
            created_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
            updated_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
        )
    )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    recent = daily["activity_feedback"]["recent"]
    entry = next(item for item in recent if item["planned_workout_id"] == historical_workout.id)

    assert entry["planned_workout_found"] is True
    assert entry["occurrence_date"] == "2026-11-20"
    assert entry["occurrence_basis"] == "planned_workout_scheduled"


@pytest.mark.asyncio
async def test_feedback_linked_to_archived_plan_workouts_uses_schedule_then_undated(
    migrated_db: SQLiteRepository,
) -> None:
    """Archived scheduled workouts resolve; archived flexible ones stay undated."""
    server, planning, _adherence = _make_server(migrated_db)
    archived_start = date(2026, 11, 16)
    plan = await planning.create_training_plan_v2(
        title="Archived block",
        goal_ids=(),
        weeks=[
            {
                "week_start": archived_start.isoformat(),
                "purpose": "history",
                "workouts": [
                    {
                        "scheduled_date": "2026-11-18",
                        "sport": "running",
                        "workout_type": "easy",
                        "distance_min_m": 8000,
                    },
                    {
                        "sport": "strength",
                        "workout_type": "strength",
                        "flexible": True,
                        "duration_min_s": 1800,
                    },
                ],
            }
        ],
    )
    assert plan.id is not None
    activated = await planning.activate_training_plan(plan.id, expected_version=0)
    archived_workouts = await planning.get_planned_workouts(
        start=archived_start,
        end=archived_start + timedelta(days=6),
        plan_id=plan.id,
    )
    scheduled = next(workout for workout in archived_workouts if workout.scheduled_date)
    flexible = next(workout for workout in archived_workouts if workout.scheduled_date is None)
    assert scheduled.id is not None
    assert flexible.id is not None
    await planning.archive_training_plan(plan.id, expected_version=activated.version)

    await _create_active_plan(planning)
    for workout_id, rpe in ((scheduled.id, 7), (flexible.id, 5)):
        await migrated_db.save_activity_feedback(
            ActivityFeedback(
                is_untracked=True,
                planned_workout_id=workout_id,
                session_rpe=rpe,
                created_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
                updated_at=datetime(2026, 12, 9, 18, tzinfo=UTC),
            )
        )

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat())
    recent = daily["activity_feedback"]["recent"]
    by_workout = {entry["planned_workout_id"]: entry for entry in recent}

    assert by_workout[scheduled.id]["occurrence_date"] == "2026-11-18"
    assert by_workout[scheduled.id]["occurrence_basis"] == "planned_workout_scheduled"
    assert by_workout[flexible.id]["occurrence_date"] is None
    assert by_workout[flexible.id]["occurrence_basis"] == "flexible_undated_workout"
    # The known archived date outranks the undated archived session.
    assert recent[0]["planned_workout_id"] == scheduled.id
