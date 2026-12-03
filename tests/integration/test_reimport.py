"""Safe reimport integration tests (Coaching v2 Phase 1, increment 1).

Safety properties under test:
- Reimport refreshes only the requested inclusive athlete-local window.
- Provider identities are upserted, not replaced; raw payloads append.
- Coaching state (goals, GPX, plans, weeks, targets, links, feelings) and
  activity/wellness primary keys survive reimport.
- Scheduled sync cursors and terminal-completion watermarks are isolated,
  including provider failures.
- A populated v2 database can be snapshotted with the SQLite backup API,
  restored as a copy, and passes integrity / foreign-key validation.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from pacebase.adapters.gpx.parser import SafeGpxParser  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.sync_service import (  # type: ignore[import-untyped]
    SyncOutcome,
    SyncService,
)
from pacebase.application.sync_window import DateWindowPlanner  # type: ignore[import-untyped]
from pacebase.cli import main  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    PlanTarget,
    PlanWeek,
    RunStreams,
)
from pacebase.domain.errors import ConfigurationError  # type: ignore[import-untyped]
from pacebase.domain.types import Page  # type: ignore[import-untyped]
from tests.integration.conftest import FakeSourceAdapter

GPX_FIXTURE = Path(__file__).parent.parent / "fixtures" / "gpx" / "valid-trail.gpx"
REIMPORT_START = date(2026, 8, 10)
REIMPORT_END = date(2026, 8, 10)


def _activity(
    external_id: str,
    *,
    start_date_local: str,
    distance: float,
) -> dict[str, Any]:
    return {
        "id": external_id,
        "type": "Run",
        "start_date_local": start_date_local,
        "elapsed_time": 3600,
        "distance": distance,
        "has_heartrate": True,
        "is_run": True,
    }


def _wellness(day: str, *, hrv: int) -> dict[str, Any]:
    return {
        "id": day,
        "calendar_date": day,
        "resting_hr": 52,
        "hrv": hrv,
        "sleep_duration": 27000,
    }


@contextmanager
def _sqlite(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def _rows(path: Path, sql: str, params: tuple[object, ...] = ()) -> list[dict[str, Any]]:
    with _sqlite(path) as connection:
        return [dict(row) for row in connection.execute(sql, params).fetchall()]


def _snapshot(source: Path, destination: Path) -> None:
    """Create a consistent snapshot with the SQLite backup API."""
    with _sqlite(source) as source_connection, _sqlite(destination) as destination_connection:
        source_connection.backup(destination_connection)


async def _seed_coaching_state(repo: SQLiteRepository, tz: Any) -> dict[str, Any]:
    """Create local coaching state that reimport must never touch."""
    planning = PlanningService(repository=repo, gpx_parser=SafeGpxParser(), tz=tz)
    gpx_xml = GPX_FIXTURE.read_text(encoding="utf-8")

    goal = await planning.create_goal(
        event="UTMB",
        target_date=date(2027, 8, 1),
        distance_m=None,
        ascent_m=None,
        status="active",
        gpx_xml=gpx_xml,
    )
    plan = await planning.create_training_plan(
        title="UTMB build",
        description="Base block",
        weeks=[
            PlanWeek(
                week_start=date(2026, 8, 10),
                outline="Base week",
                targets=[
                    PlanTarget(
                        kind="long_run",
                        distance_m=25000.0,
                        duration_s=None,
                        ascent_m=300.0,
                        description="Trail long run",
                    ),
                    PlanTarget(
                        kind="speed",
                        distance_m=5000.0,
                        duration_s=1200,
                        ascent_m=None,
                        description=None,
                    ),
                ],
            )
        ],
        goal_ids=[goal.id],
    )
    feeling = await planning.record_subjective_feeling(
        energy=4,
        sleep_quality=3,
        soreness=2,
        stress=2,
        motivation=5,
        note="steady",
        timestamp=datetime(2026, 8, 10, 20, 0, tzinfo=UTC),
    )
    return {"goal": goal, "plan": plan, "feeling": feeling, "gpx_xml": gpx_xml}


@pytest.fixture
def fake_runtime_service() -> Any:
    """Return a fake sync service that records CLI reimport calls."""

    class FakeSyncService:
        def __init__(self) -> None:
            self.calls: list[tuple[date, date]] = []

        async def reimport(self, *, start: date, end: date) -> SyncOutcome:
            self.calls.append((start, end))
            return SyncOutcome(
                exit_code=0,
                raw_payloads_written=2,
                activities_written=1,
                wellness_written=1,
                streams_written=0,
                item_error_count=0,
            )

        async def sync(self) -> SyncOutcome:  # pragma: no cover - must not run
            raise AssertionError("reimport must not invoke ordinary sync")

    return FakeSyncService()


@pytest.mark.asyncio
async def test_reimport_refreshes_old_activity_and_preserves_local_state(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
    db_path: Path,
    tmp_path: Path,
) -> None:
    """Reimport is an in-place upsert that leaves coaching state and IDs alone."""
    repo = migrated_db
    service = SyncService(source=fake_source, repository=repo)

    fake_source.activities_pages = [
        Page(
            items=[
                _activity(
                    "a-old",
                    start_date_local="2026-08-10T06:00:00",
                    distance=10000.0,
                ),
                _activity(
                    "a-outside",
                    start_date_local="2026-07-01T06:00:00",
                    distance=5000.0,
                ),
            ],
            next_cursor=None,
        )
    ]
    fake_source.wellness_pages = [
        Page(
            items=[
                _wellness("2026-08-10", hrv=70),
                _wellness("2026-07-01", hrv=60),
            ],
            next_cursor=None,
        )
    ]
    fake_source.streams_map["a-old"] = RunStreams(
        hr=[(datetime(2026, 8, 10, 6, 0, tzinfo=UTC), 140.0)],
        pace=[(datetime(2026, 8, 10, 6, 0, tzinfo=UTC), 300.0)],
    )
    first = await service.sync()
    assert first.exit_code == 0

    coaching = await _seed_coaching_state(repo, UTC)
    assert coaching["goal"].id is not None
    assert coaching["plan"].id is not None
    assert coaching["feeling"].id is not None

    cursor_time = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)
    await repo.set_cursor("activities", "scheduled-activities", cursor_time)
    await repo.set_cursor("wellness", "scheduled-wellness", cursor_time)

    before_latest = await repo.latest_terminal_completed_at()
    before_runs = _rows(db_path, "SELECT * FROM sync_runs ORDER BY id")
    before_activity = await repo.get_activity("a-old")
    before_outside = await repo.get_activity("a-outside")
    before_wellness = await repo.get_wellness(REIMPORT_START)
    before_raw = _rows(db_path, "SELECT * FROM raw_payloads ORDER BY id")
    before_goal_rows = _rows(db_path, "SELECT * FROM goals ORDER BY id")
    before_plan_rows = _rows(db_path, "SELECT * FROM plans ORDER BY id")
    before_week_rows = _rows(db_path, "SELECT * FROM plan_weeks ORDER BY id")
    before_target_rows = _rows(db_path, "SELECT * FROM plan_targets ORDER BY id")
    before_link_rows = _rows(db_path, "SELECT * FROM plan_goal_links ORDER BY plan_id, goal_id")
    before_feeling_rows = _rows(db_path, "SELECT * FROM subjective_feelings ORDER BY id")

    assert before_activity is not None
    assert before_outside is not None
    assert before_wellness is not None
    assert before_activity.id is not None
    assert before_wellness.id is not None
    assert len(before_week_rows) == 1
    assert len(before_target_rows) == 2
    assert len(before_link_rows) == 1

    snapshot = tmp_path / "snapshot.db"
    _snapshot(db_path, snapshot)

    fake_source.activities_pages = [
        Page(
            items=[
                _activity(
                    "a-old",
                    start_date_local="2026-08-10T06:00:00",
                    distance=11000.0,
                )
            ],
            next_cursor="reimport-page",
        )
    ]
    fake_source.wellness_pages = [
        Page(items=[_wellness("2026-08-10", hrv=80)], next_cursor="reimport-page")
    ]
    fake_source.streams_map["a-old"] = RunStreams(
        hr=[(datetime(2026, 8, 10, 6, 0, tzinfo=UTC), 150.0)],
        pace=[(datetime(2026, 8, 10, 6, 0, tzinfo=UTC), 310.0)],
    )

    outcome = await service.reimport(start=REIMPORT_START, end=REIMPORT_END)

    assert outcome.exit_code == 0
    assert outcome.activities_written == 1
    assert outcome.wellness_written == 1
    assert outcome.raw_payloads_written == 2
    assert outcome.item_error_count == 0

    after_activity = await repo.get_activity("a-old")
    after_outside = await repo.get_activity("a-outside")
    after_wellness = await repo.get_wellness(REIMPORT_START)
    assert after_activity is not None
    assert after_outside is not None
    assert after_wellness is not None
    assert after_activity.id == before_activity.id
    assert after_activity.distance == 11000.0
    assert after_outside.id == before_outside.id
    assert after_outside.distance == 5000.0
    assert after_wellness.id == before_wellness.id
    assert after_wellness.hrv == 80
    assert await repo.activity_count() == 2
    assert await repo.wellness_count() == 2

    after_raw = _rows(db_path, "SELECT * FROM raw_payloads ORDER BY id")
    assert after_raw[: len(before_raw)] == before_raw
    reimport_raw = after_raw[len(before_raw) :]
    assert len(reimport_raw) == 2
    assert {row["entity_type"] for row in reimport_raw} == {"activity", "wellness"}
    activity_raw = next(row for row in reimport_raw if row["entity_type"] == "activity")
    assert activity_raw["entity_external_id"] == "a-old"
    assert json.loads(activity_raw["payload_json"])["distance"] == 11000.0

    assert _rows(db_path, "SELECT * FROM goals ORDER BY id") == before_goal_rows
    assert _rows(db_path, "SELECT * FROM plans ORDER BY id") == before_plan_rows
    assert _rows(db_path, "SELECT * FROM plan_weeks ORDER BY id") == before_week_rows
    assert _rows(db_path, "SELECT * FROM plan_targets ORDER BY id") == before_target_rows
    assert (
        _rows(db_path, "SELECT * FROM plan_goal_links ORDER BY plan_id, goal_id")
        == before_link_rows
    )
    assert _rows(db_path, "SELECT * FROM subjective_feelings ORDER BY id") == before_feeling_rows

    activities_cursor = await repo.get_cursor("activities")
    wellness_cursor = await repo.get_cursor("wellness")
    assert activities_cursor is not None
    assert wellness_cursor is not None
    assert activities_cursor.last_cursor_value == "scheduled-activities"
    assert wellness_cursor.last_cursor_value == "scheduled-wellness"
    assert activities_cursor.last_synced_at == cursor_time
    assert wellness_cursor.last_synced_at == cursor_time
    assert await repo.latest_terminal_completed_at() == before_latest
    assert _rows(db_path, "SELECT * FROM sync_runs ORDER BY id") == before_runs

    # Restore the snapshot as a copy and validate both data and integrity.
    restored = tmp_path / "restored.db"
    shutil.copy2(snapshot, restored)
    with _sqlite(restored) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    async with open_database(restored) as restored_db:
        restored_repo = SQLiteRepository(restored_db)
        restored_activity = await restored_repo.get_activity("a-old")
        restored_wellness = await restored_repo.get_wellness(REIMPORT_START)
        restored_goal = await restored_repo.get_goal(coaching["goal"].id)
        restored_plan = await restored_repo.get_plan(coaching["plan"].id)
        restored_feeling = await restored_repo.get_feeling(coaching["feeling"].id)
        assert restored_activity is not None
        assert restored_wellness is not None
        assert restored_goal is not None
        assert restored_plan is not None
        assert restored_feeling is not None
        assert restored_activity.id == before_activity.id
        assert restored_activity.distance == 10000.0
        assert restored_wellness.id == before_wellness.id
        assert restored_wellness.hrv == 70
        assert restored_goal.gpx_xml == coaching["gpx_xml"]
        assert restored_goal.route is not None
        assert restored_goal.route.route_geojson is not None
        assert restored_plan.id == coaching["plan"].id
        assert [target.kind for target in restored_plan.weeks[0].targets] == [
            "long_run",
            "speed",
        ]
        assert restored_plan.goal_ids == [coaching["goal"].id]
        assert restored_feeling.id == coaching["feeling"].id
        assert restored_feeling.note == "steady"
        assert _rows(restored, "SELECT * FROM goals ORDER BY id") == before_goal_rows
        assert _rows(restored, "SELECT * FROM plans ORDER BY id") == before_plan_rows
        assert _rows(restored, "SELECT * FROM plan_targets ORDER BY id") == before_target_rows
        assert _rows(restored, "SELECT * FROM plan_goal_links ORDER BY plan_id, goal_id") == (
            before_link_rows
        )
        assert _rows(restored, "SELECT * FROM subjective_feelings ORDER BY id") == (
            before_feeling_rows
        )


@pytest.mark.asyncio
async def test_reimport_failure_leaves_scheduled_state_untouched(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
    db_path: Path,
) -> None:
    """Provider failure during reimport must not touch cursors or watermarks."""
    repo = migrated_db
    service = SyncService(source=fake_source, repository=repo)
    fake_source.activities_pages = [
        Page(
            items=[
                _activity(
                    "a-old",
                    start_date_local="2026-08-10T06:00:00",
                    distance=10000.0,
                )
            ],
            next_cursor=None,
        )
    ]
    fake_source.wellness_pages = [Page(items=[_wellness("2026-08-10", hrv=70)], next_cursor=None)]
    assert (await service.sync()).exit_code == 0

    cursor_time = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)
    await repo.set_cursor("activities", "scheduled-activities", cursor_time)
    await repo.set_cursor("wellness", "scheduled-wellness", cursor_time)
    before_latest = await repo.latest_terminal_completed_at()
    before_runs = _rows(db_path, "SELECT * FROM sync_runs ORDER BY id")
    before_raw = _rows(db_path, "SELECT * FROM raw_payloads ORDER BY id")
    before_activity = await repo.get_activity("a-old")
    assert before_activity is not None

    fake_source.failure_mode = "transport"
    outcome = await service.reimport(start=REIMPORT_START, end=REIMPORT_END)

    assert outcome.exit_code == 1
    assert outcome.activities_written == 0
    assert outcome.wellness_written == 0
    activities_cursor = await repo.get_cursor("activities")
    wellness_cursor = await repo.get_cursor("wellness")
    assert activities_cursor is not None
    assert wellness_cursor is not None
    assert activities_cursor.last_cursor_value == "scheduled-activities"
    assert wellness_cursor.last_cursor_value == "scheduled-wellness"
    assert await repo.latest_terminal_completed_at() == before_latest
    assert _rows(db_path, "SELECT * FROM sync_runs ORDER BY id") == before_runs
    assert _rows(db_path, "SELECT * FROM raw_payloads ORDER BY id") == before_raw
    after_activity = await repo.get_activity("a-old")
    assert after_activity is not None
    assert after_activity.id == before_activity.id
    assert after_activity.distance == 10000.0


@pytest.mark.asyncio
async def test_reimport_rejects_reversed_range(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
) -> None:
    """The service rejects an inverted inclusive window before calling the source."""
    service = SyncService(source=fake_source, repository=migrated_db)

    with pytest.raises(ConfigurationError):
        await service.reimport(start=date(2026, 8, 11), end=date(2026, 8, 10))


@pytest.mark.asyncio
async def test_reimport_does_not_alter_ordinary_sync_cursor_or_watermark(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
    db_path: Path,
) -> None:
    """Scheduled sync keeps its own cursor and terminal-run semantics after reimport."""
    repo = migrated_db
    service = SyncService(
        source=fake_source,
        repository=repo,
        window_planner=DateWindowPlanner(today=date(2026, 8, 11)),
    )
    fake_source.activities_pages = [
        Page(
            items=[
                _activity(
                    "a-old",
                    start_date_local="2026-08-10T06:00:00",
                    distance=10000.0,
                )
            ],
            next_cursor="scheduled-1",
        )
    ]
    fake_source.wellness_pages = [Page(items=[], next_cursor=None)]
    assert (await service.sync()).exit_code == 0
    # Pin the first run's completion to the injected planner's day so the
    # post-reimport incremental window stays deterministic and non-inverted.
    with _sqlite(db_path) as connection:
        connection.execute(
            "UPDATE sync_runs SET completed_at = ?",
            ("2026-08-11T12:00:00+00:00",),
        )
        connection.commit()
    runs_after_first = len(_rows(db_path, "SELECT * FROM sync_runs"))
    latest_after_first = await repo.latest_terminal_completed_at()
    assert await repo.cursor_value("activities") == "scheduled-1"

    fake_source.activities_pages = [
        Page(
            items=[
                _activity(
                    "a-old",
                    start_date_local="2026-08-10T06:00:00",
                    distance=11000.0,
                )
            ],
            next_cursor="reimport-token",
        )
    ]
    fake_source.wellness_pages = [
        Page(items=[_wellness("2026-08-10", hrv=80)], next_cursor="reimport-token")
    ]
    await service.reimport(start=REIMPORT_START, end=REIMPORT_END)

    assert await repo.cursor_value("activities") == "scheduled-1"
    assert await repo.cursor_value("wellness") is None
    assert await repo.latest_terminal_completed_at() == latest_after_first
    assert len(_rows(db_path, "SELECT * FROM sync_runs")) == runs_after_first

    fake_source.activities_pages = [
        Page(
            items=[
                _activity(
                    "a-old",
                    start_date_local="2026-08-10T06:00:00",
                    distance=12000.0,
                )
            ],
            next_cursor="scheduled-2",
        )
    ]
    fake_source.wellness_pages = [Page(items=[], next_cursor=None)]
    assert (await service.sync()).exit_code == 0

    assert await repo.cursor_value("activities") == "scheduled-2"
    assert len(_rows(db_path, "SELECT * FROM sync_runs")) == runs_after_first + 1


def test_cli_reimport_passes_inclusive_dates(
    fake_runtime_service: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The CLI forwards both inclusive bounds and prints the outcome JSON."""

    def build() -> tuple[Any, Any, Any]:
        return (object(), fake_runtime_service, object())

    result = main(
        argv=["reimport", "--start", "2026-08-10", "--end", "2026-08-10"],
        runtime_factory=build,
    )

    assert result == 0
    assert fake_runtime_service.calls == [(REIMPORT_START, REIMPORT_END)]
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 0
    assert payload["activities_written"] == 1


def test_cli_reimport_reports_future_end_as_configuration_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A future end rejected by the service must exit 2 with a clear message."""

    class FutureRejectingService:
        async def reimport(self, *, start: date, end: date) -> SyncOutcome:
            raise ConfigurationError(
                f"reimport end ({end.isoformat()}) is after athlete-local today"
            )

        async def sync(self) -> SyncOutcome:  # pragma: no cover - must not run
            raise AssertionError("reimport must not invoke ordinary sync")

    def build() -> tuple[Any, Any, Any]:
        return (object(), FutureRejectingService(), object())

    result = main(
        argv=["reimport", "--start", "2026-08-10", "--end", "2026-08-11"],
        runtime_factory=build,
    )

    assert result == 2
    captured = capsys.readouterr()
    assert "athlete-local today" in captured.err
    assert captured.out == ""


def test_cli_reimport_rejects_reversed_range(
    fake_runtime_service: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reversed bounds exit non-zero without calling the service."""

    def build() -> tuple[Any, Any, Any]:
        return (object(), fake_runtime_service, object())

    result = main(
        argv=["reimport", "--start", "2026-08-11", "--end", "2026-08-10"],
        runtime_factory=build,
    )

    assert result != 0
    assert fake_runtime_service.calls == []
    stderr = capsys.readouterr().err.lower()
    assert "start" in stderr
    assert "end" in stderr


@pytest.mark.parametrize(
    "argv",
    [
        ["reimport", "--start", "2026-08-10"],
        ["reimport", "--end", "2026-08-10"],
        ["reimport", "--start", "not-a-date", "--end", "2026-08-10"],
    ],
)
def test_cli_reimport_rejects_invalid_arguments(
    argv: list[str],
    fake_runtime_service: Any,
) -> None:
    """Missing or malformed bounds fail during argument parsing."""

    def build() -> tuple[Any, Any, Any]:
        return (object(), fake_runtime_service, object())

    assert main(argv=argv, runtime_factory=build) != 0
    assert fake_runtime_service.calls == []
