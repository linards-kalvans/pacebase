"""Measure serialized ``get_coaching_context`` payload sizes on synthetic history.

NOT a pytest test: the filename deliberately omits the ``test_`` prefix, so
pytest does not collect it and it cannot interfere with the suite. Run with:

    uv run python tests/measure_coaching_context_payload.py

The harness builds a throwaway SQLite database in a temporary directory,
seeds a deterministic twelve-month synthetic training history plus coaching
state (profile, plan, goals, feelings, activity feedback, constraints and sync
metadata), then calls the real FastMCP ``get_coaching_context`` tool for each
scope and measures the serialized structured payload.

No athlete data, no network, no production database and no source edits.
"""

from __future__ import annotations

import asyncio
import json
import random
import tempfile
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from pacebase.adapters.mcp.server import create_server
from pacebase.adapters.sqlite.database import open_database, run_migrations
from pacebase.adapters.sqlite.repositories import SQLiteRepository
from pacebase.application.activity_feedback_service import ActivityFeedbackService
from pacebase.application.coaching_context_service import CoachingContextService
from pacebase.application.plan_adherence_service import PlanAdherenceService
from pacebase.application.planning_service import PlanningService
from pacebase.application.query_service import QueryService
from pacebase.domain.entities import Activity, DailyWellness

TZ = UTC
HISTORY_DAYS = 365
SCOPES = ("daily", "weekly", "season", "race")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not exercised by this measurement")


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _activity_rows(today: date) -> list[Activity]:
    """Deterministic ~5 sessions/week for a year of plausible running."""
    rng = random.Random(20261203)
    rows: list[Activity] = []
    index = 0
    for offset in range(HISTORY_DAYS, 0, -1):
        day = today - timedelta(days=offset)
        weekday = day.weekday()
        if weekday == 0:  # Monday easy
            sessions = [("Run", 9.0, 330.0, 25.0, "easy")]
        elif weekday == 1:  # Tuesday intervals
            sessions = [("Run", 11.0, 300.0, 60.0, "intervals")]
        elif weekday == 2:  # Wednesday cross-training
            sessions = [("Ride", 42.0, 120.0, 260.0, "endurance")]
        elif weekday == 3:  # Thursday threshold
            sessions = [("Run", 13.0, 285.0, 90.0, "threshold")]
        elif weekday == 4:  # Friday rest
            sessions = []
        elif weekday == 5:  # Saturday long trail run
            sessions = [("Run", 24.0, 360.0, 620.0, "long")]
        else:  # Sunday recovery
            sessions = [("Run", 7.0, 390.0, 20.0, "recovery")]
        for sport, base_km, base_pace, ascent, kind in sessions:
            index += 1
            distance = round((base_km + rng.uniform(-0.8, 0.8)) * 1000.0, 1)
            pace = max(230.0, base_pace + rng.uniform(-12.0, 12.0))
            duration = round(distance / 1000.0 * pace)
            start = datetime(day.year, day.month, day.day, 6, 30, tzinfo=TZ) + timedelta(
                minutes=rng.randint(0, 90)
            )
            avg_hr = int(rng.uniform(128, 168)) if sport == "Run" else int(rng.uniform(110, 140))
            rows.append(
                Activity(
                    source="intervals",
                    external_id=f"synthetic-{index:04d}-{kind}",
                    activity_type=sport,
                    start_time=start,
                    source_updated_at=start + timedelta(hours=2),
                    duration=duration,
                    distance=distance,
                    elevation_gain=ascent + rng.uniform(0.0, 40.0),
                    average_hr=avg_hr,
                    max_hr=min(196, avg_hr + int(rng.uniform(12, 30))),
                    average_pace=pace if sport == "Run" else None,
                    average_speed=round(1000.0 / pace, 3),
                    training_load=round(duration / 60.0 * rng.uniform(3.0, 7.5), 1),
                    perceived_effort=rng.randint(3, 8),
                )
            )
    return rows


def _wellness_rows(today: date) -> list[DailyWellness]:
    rng = random.Random(7)
    rows: list[DailyWellness] = []
    for offset in range(HISTORY_DAYS, -1, -1):
        day = today - timedelta(days=offset)
        rows.append(
            DailyWellness(
                date=day,
                source_updated_at=datetime(day.year, day.month, day.day, 5, 0, tzinfo=TZ),
                resting_hr=int(rng.uniform(46, 56)),
                hrv=round(rng.uniform(52.0, 96.0), 1),
                hrv_type="sdnn",
                sleep_duration=round(rng.uniform(6.2, 8.6), 2),
                sleep_score=round(rng.uniform(68.0, 94.0), 1),
                stress=round(rng.uniform(10.0, 42.0), 1),
                readiness=round(rng.uniform(58.0, 92.0), 1),
                weight=round(rng.uniform(69.0, 72.5), 1),
                vo2max=round(rng.uniform(53.0, 57.0), 1),
            )
        )
    return rows


def _plan_weeks(today: date) -> list[dict[str, Any]]:
    """A 24-week plan from sixteen weeks back through the race date."""
    start = _monday(today) - timedelta(days=16 * 7)
    weeks: list[dict[str, Any]] = []
    template = [
        (
            0,
            "easy",
            8_000,
            11_000,
            45,
            70,
            "Easy aerobic run with 4 x 20 s strides on flat pavement",
        ),
        (
            1,
            "intervals",
            9_000,
            12_000,
            50,
            75,
            "Intervals: 3 x 8 min at threshold with 3 min float recovery",
        ),
        (
            2,
            "cross_training",
            38_000,
            50_000,
            90,
            140,
            "Steady aerobic ride, cadence focus, fuelling rehearsal",
        ),
        (
            3,
            "threshold",
            11_000,
            14_000,
            55,
            80,
            "Threshold cruise intervals: 2 x 15 min at half-marathon effort",
        ),
        (
            5,
            "long",
            20_000,
            30_000,
            100,
            200,
            "Long trail run with 600 m climbing, hike the steep grades",
        ),
        (
            6,
            "recovery",
            6_000,
            8_000,
            35,
            55,
            "Very easy recovery jog on soft ground, keep heart rate low",
        ),
    ]
    for week_index in range(24):
        week_start = start + timedelta(days=7 * week_index)
        workouts = []
        for weekday, workout_type, dmin, dmax, tmin, tmax, description in template:
            scheduled = week_start + timedelta(days=weekday)
            workouts.append(
                {
                    "scheduled_date": scheduled.isoformat(),
                    "sport": "cycling" if workout_type == "cross_training" else "running",
                    "workout_type": workout_type,
                    "description": description,
                    "distance_min_m": dmin,
                    "distance_max_m": dmax,
                    "duration_min_s": tmin * 60,
                    "duration_max_s": tmax * 60,
                    "priority": "high" if workout_type in {"intervals", "long"} else "normal",
                }
            )
        # One undated flexible strength session per week.
        workouts.append(
            {
                "sport": "strength",
                "workout_type": "strength",
                "description": "Flexible 30 min general strength and mobility circuit",
                "duration_min_s": 1800,
                "duration_max_s": 2400,
                "flexible": True,
            }
        )
        weeks.append(
            {
                "week_start": week_start.isoformat(),
                "purpose": "build" if week_index % 4 != 3 else "recovery",
                "recovery_week": week_index % 4 == 3,
                "outline": "Aerobic base with one quality session and one long trail run",
                "targets": [
                    {"metric": "run_distance", "unit": "m", "min": 45_000, "max": 60_000},
                    {"metric": "run_duration", "unit": "s", "min": 18_000, "max": 26_000},
                ],
                "workouts": workouts,
            }
        )
    return weeks


async def _seed_history(repo: SQLiteRepository, today: date) -> tuple[int, int]:
    activities = _activity_rows(today)
    wellness = _wellness_rows(today)
    await repo.persist_page(
        raw_payloads=[],
        activities=activities,
        wellness=wellness,
        streams=None,
        cursor=None,
    )
    return len(activities), len(wellness)


async def _clean_attempt(repo: SQLiteRepository, dataset: str, *, start: date, end: date) -> None:
    attempt = await repo.start_dataset_attempt(
        dataset=dataset,
        request_kind="scheduled",
        requested_start=start,
        requested_end=end,
    )
    await repo.finish_dataset_attempt(attempt.id or 0, "clean")


async def _seed_coaching_state(
    repo: SQLiteRepository,
    planning: PlanningService,
    feedback: ActivityFeedbackService,
    today: date,
) -> dict[str, int]:
    await planning.update_athlete_profile(
        patch={
            "primary_sport": "running",
            "secondary_sports": ["cycling", "strength"],
            "terrain_preferences": ["trail", "road"],
            "preferred_long_run_days": ["saturday"],
            "available_days": ["monday", "tuesday", "wednesday", "thursday", "saturday", "sunday"],
            "availability": [
                {"day": day, "min_duration_s": 1800, "max_duration_s": 7200}
                for day in (
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                )
            ],
            "coaching_preferences": {"planning_detail": "weekly"},
            "hrv_references": [
                {
                    "source": "manual",
                    "unit": "ms",
                    "measurement_type": "sdnn",
                    "reference_kind": "nightly",
                    "lower_bound": 50,
                    "upper_bound": 90,
                    "effective_date": (today - timedelta(days=30)).isoformat(),
                }
            ],
        }
    )

    race_id = await planning.create_goal(
        event="Autumn trail marathon",
        target_date=today + timedelta(days=30),
        distance_m=42_195.0,
        ascent_m=1_450.0,
        status="active",
        gpx_xml=None,
        goal_type="race",
        priority="A",
        category="running",
        terrain="trail",
        target_time_s=4 * 3600,
        notes="A-race, trail marathon with sustained climbing in the second half",
    )
    assert race_id.id is not None
    season_race = await planning.create_goal(
        event="Winter half marathon",
        target_date=today + timedelta(days=150),
        distance_m=21_097.5,
        ascent_m=180.0,
        status="active",
        gpx_xml=None,
        goal_type="race",
        priority="B",
        category="running",
        terrain="road",
    )
    assert season_race.id is not None
    await planning.create_goal(
        event="Weekly volume target",
        target_date=None,
        distance_m=None,
        ascent_m=None,
        status="active",
        gpx_xml=None,
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=45_000.0,
        target_max=60_000.0,
    )
    await planning.create_goal(
        event="Weekly consistency target",
        target_date=None,
        distance_m=None,
        ascent_m=None,
        status="active",
        gpx_xml=None,
        goal_type="consistency",
        metric="run_session_count",
        unit="count",
        period="calendar_week",
        target_min=5.0,
        target_max=6.0,
    )
    await planning.create_goal(
        event="Block volume focus",
        target_date=today + timedelta(days=30),
        distance_m=None,
        ascent_m=None,
        status="active",
        gpx_xml=None,
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="once",
        target_min=120_000.0,
        effective_start=today + timedelta(days=10),
    )
    await planning.create_goal(
        event="Completed base block",
        target_date=today - timedelta(days=2),
        distance_m=None,
        ascent_m=None,
        status="active",
        gpx_xml=None,
        goal_type="volume",
        metric="run_distance",
        unit="m",
        period="once",
        target_min=100_000.0,
        effective_start=today - timedelta(days=30),
    )

    for index, constraint_type in enumerate(("time", "load_restriction", "travel")):
        await planning.create_training_constraint(
            constraint_type=constraint_type,
            start_date=today - timedelta(days=5 + index),
            end_date=today + timedelta(days=10 + index),
            notes=f"Synthetic constraint {index}: keep weekly load manageable",
        )

    for offset in range(10):
        await planning.record_subjective_feeling(
            energy=max(1, 5 - offset % 4),
            sleep_quality=max(1, 4 - offset % 3),
            soreness=min(5, 2 + offset % 3),
            stress=min(5, 3 + offset % 2),
            motivation=max(1, 4 - offset % 3),
            note="Synthetic daily check-in with legs and sleep notes",
            timestamp=datetime(today.year, today.month, today.day, 7, 0, tzinfo=TZ)
            - timedelta(days=offset),
        )

    activities = _activity_rows(today)
    linked = sorted(
        (a for a in activities if a.start_time is not None),
        key=lambda a: a.start_time,
        reverse=True,
    )[:12]
    for position, activity in enumerate(linked):
        await feedback.record_activity_feedback(
            activity_source=activity.source,
            external_activity_id=activity.external_id,
            session_rpe=min(10, 4 + position % 6),
            perceived_difficulty=min(5, 2 + position % 3),
            enjoyment=min(5, 3 + position % 3),
            discomfort_notes="Mild tightness in left calf during final kilometres",
            notes="Synthetic post-session note about fuelling and pace discipline",
        )

    weeks = _plan_weeks(today)
    plan = await planning.create_training_plan_v2(
        title="Synthetic 24-week trail marathon build",
        description="Deterministic synthetic plan used only for context size measurement",
        goal_ids=(race_id.id, season_race.id),
        blocks=[
            {
                "title": "Aerobic base",
                "phase": "base",
                "purpose": "Build easy volume and durability",
                "start_date": weeks[0]["week_start"],
                "end_date": weeks[7]["week_start"],
            },
            {
                "title": "Threshold build",
                "phase": "build",
                "purpose": "Raise sustainable pace and climbing strength",
                "start_date": weeks[8]["week_start"],
                "end_date": weeks[15]["week_start"],
            },
            {
                "title": "Race specific",
                "phase": "peak",
                "purpose": "Sharpen trail-specific endurance and fuelling",
                "start_date": weeks[16]["week_start"],
                "end_date": weeks[23]["week_start"],
            },
        ],
        weeks=weeks,
    )
    assert plan.id is not None
    await planning.activate_training_plan(plan.id, expected_version=0)

    await _clean_attempt(repo, "activities", start=today - timedelta(days=30), end=today)
    await _clean_attempt(repo, "wellness", start=today - timedelta(days=30), end=today)

    workouts = sum(len(week["workouts"]) for week in weeks)
    return {
        "goals": 6,
        "constraints": 3,
        "feelings": 10,
        "activity_feedback": len(linked),
        "plan_weeks": len(weeks),
        "plan_workouts": workouts,
    }


def _build_server(
    repo: SQLiteRepository,
) -> tuple[Any, PlanningService, ActivityFeedbackService]:
    query = QueryService(repository=repo, tz=TZ)
    planning = PlanningService(
        repository=repo,
        gpx_parser=_NoGpxParser(),
        tz=TZ,
        progress_source=query,
    )
    adherence = PlanAdherenceService(planning_service=planning, query_service=query, tz=TZ)
    feedback = ActivityFeedbackService(repository=repo)
    context = CoachingContextService(
        planning_service=planning,
        query_service=query,
        plan_adherence_service=adherence,
        activity_feedback_service=feedback,
        tz=TZ,
    )
    server = create_server(
        query,
        planning_service=planning,
        activity_feedback_service=feedback,
        plan_adherence_service=adherence,
        coaching_context_service=context,
    )
    return server, planning, feedback


async def _invoke(server: Any, scope: str, today: date) -> dict[str, Any]:
    for tool in await server._inner.list_tools():
        if tool.name == "get_coaching_context":
            result = await tool.run({"scope": scope, "target_date": today.isoformat()})
            assert result.structured_content is not None
            return dict(result.structured_content)
    raise AssertionError("get_coaching_context tool is not registered")


def _sizes(payload: dict[str, Any]) -> dict[str, Any]:
    compact = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    spaced = json.dumps(payload, ensure_ascii=False)
    sections = {
        key: len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        for key, value in payload.items()
    }
    return {
        "compact_bytes": len(compact.encode("utf-8")),
        "spaced_bytes": len(spaced.encode("utf-8")),
        "sections": dict(sorted(sections.items(), key=lambda item: item[1], reverse=True)),
    }


def _shape(payload: dict[str, Any]) -> dict[str, Any]:
    training = payload.get("training") or {}
    goals = payload.get("goals") or {}
    plan = payload.get("plan") or {}
    preparation = payload.get("preparation") or {}
    goal_progress = goals.get("progress") or preparation.get("goal_progress") or []
    return {
        "recent_sessions": len(training.get("recent_sessions") or []),
        "recent_sessions_truncated": training.get("recent_sessions_truncated", "n/a"),
        "weekly_history": len(training.get("weekly_history") or []),
        "has_athlete_summary": training.get("athlete_summary") is not None,
        "active_goals": len(goals.get("active") or []),
        "active_goals_truncated": goals.get("active_truncated"),
        "upcoming_races": len(goals.get("upcoming_races") or []),
        "goal_progress": len(goal_progress),
        "plan_weeks": len(plan.get("weeks") or []),
        "plan_weeks_truncated": plan.get("weeks_truncated"),
        "current_week_workouts": len((plan.get("current_week") or {}).get("workouts") or []),
        "todays_workouts": len(plan.get("todays_workouts") or []),
        "upcoming_key_sessions": len(plan.get("upcoming_key_sessions") or []),
        "weekly_targets": len(plan.get("weekly_targets") or []),
        "feelings": len((payload.get("subjective_feedback") or {}).get("recent") or []),
        "activity_feedback": len((payload.get("activity_feedback") or {}).get("recent") or []),
        "constraints": len((payload.get("athlete") or {}).get("active_constraints") or []),
        "warnings": sorted(payload.get("warnings") or []),
        "limitations": sorted(payload.get("limitations") or []),
        "missing": sorted(payload.get("missing") or []),
    }


async def _run() -> dict[str, Any]:
    today = datetime.now(TZ).date()
    with tempfile.TemporaryDirectory(prefix="pacebase-context-measure-") as tmp:
        db_path = Path(tmp) / "measure.db"
        async with open_database(db_path) as db:
            await run_migrations(db)
            repo = SQLiteRepository(db)
            activity_count, wellness_count = await _seed_history(repo, today)
            server, planning, feedback = _build_server(repo)
            coaching_counts = await _seed_coaching_state(repo, planning, feedback, today)

            measurements: dict[str, Any] = {}
            for scope in SCOPES:
                started = time.perf_counter()
                payload = await _invoke(server, scope, today)
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
                sizes = _sizes(payload)
                measurements[scope] = {
                    "compact_bytes": sizes["compact_bytes"],
                    "spaced_bytes": sizes["spaced_bytes"],
                    "elapsed_ms": elapsed_ms,
                    "sections": sizes["sections"],
                    "shape": _shape(payload),
                }
            db_size = sum(path.stat().st_size for path in db_path.parent.glob(f"{db_path.name}*"))
    return {
        "as_of": today.isoformat(),
        "timezone": "UTC",
        "dataset": {
            "activities": activity_count,
            "wellness_days": wellness_count,
            **coaching_counts,
            "sqlite_files_bytes": db_size,
        },
        "scopes": measurements,
    }


def main() -> None:
    summary = asyncio.run(_run())
    print(json.dumps(summary, indent=2))
    print()
    print("compact payload bytes (separators=(',', ':'))")
    for scope, data in summary["scopes"].items():
        print(
            f"  {scope:6s} {data['compact_bytes']:>7d} B"
            f"  {data['compact_bytes'] / 1024:6.1f} KiB"
            f"  ({data['spaced_bytes']} B with spaces)"
        )


if __name__ == "__main__":
    main()
