"""Offline FastMCP contracts for the aggregated coaching-context read tool."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.coaching_context_service import (  # type: ignore[import-untyped]
    CoachingContextService,
)
from pacebase.application.plan_adherence_service import (  # type: ignore[import-untyped]
    PlanAdherenceService,
)
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]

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
) -> tuple[Any, PlanningService, PlanAdherenceService]:
    query = QueryService(repository=repository, tz=tz)
    planning = PlanningService(
        repository=repository,
        gpx_parser=_NoGpxParser(),
        tz=tz,
        clock=_FixedClock(today),
    )
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=query,
        tz=tz,
    )
    context = CoachingContextService(
        planning_service=planning,
        query_service=query,
        plan_adherence_service=adherence,
        tz=tz,
    )
    server = create_server(
        query,
        planning_service=planning,
        plan_adherence_service=adherence,
        coaching_context_service=context,
    )
    return server, planning, adherence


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

    assert payload["schema_version"] == "1.0"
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
async def test_goal_progress_not_queried_outside_race_scope(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, planning, _adherence = _make_server(migrated_db)
    goal_id = await _create_goal(
        planning,
        event="Volume goal",
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=30000,
    )

    async def _fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("goal progress must not be queried outside race scope")

    monkeypatch.setattr(planning, "get_goal_progress", _fail)

    daily = await _invoke(server, scope="daily", target_date=AS_OF.isoformat(), goal_id=goal_id)

    assert daily["goals"]["selected"]["id"] == goal_id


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
