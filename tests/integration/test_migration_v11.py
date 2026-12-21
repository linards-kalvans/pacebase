"""v10 → v11 dataset attempt failure-column repair tests.

Some real v10 databases carry ``dataset_sync_attempts.error_summary`` while the
repositories read and write ``error_reason``. A normally migrated v10 database
already has ``error_reason``. v11 converges both shapes on ``error_reason``,
preserving stored failure values, and fails loudly without changing the schema
or version when the column state is ambiguous (both or neither present).

All databases here are isolated temporary files; no real athlete database is
read or written.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite
import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    SCHEMA_VERSION,
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema import apply_initial_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v2 import apply_v2_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v3 import apply_v3_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v4 import apply_v4_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v5 import apply_v5_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v6 import apply_v6_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v7 import apply_v7_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v8 import apply_v8_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v9 import apply_v9_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v10 import apply_v10_schema  # type: ignore[import-untyped]
from pacebase.application.coaching_context_service import (  # type: ignore[import-untyped]
    CoachingContextService,
)
from pacebase.application.plan_adherence_service import (  # type: ignore[import-untyped]
    PlanAdherenceService,
)
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.errors import SchemaRepairError  # type: ignore[import-untyped]

UTC_ZONE = ZoneInfo("UTC")
AS_OF = date(2026, 8, 11)


async def _attempt_rows(
    db: aiosqlite.Connection, column: str = "error_reason"
) -> list[dict[str, Any]]:
    db.row_factory = aiosqlite.Row
    cursor = await db.execute(
        "SELECT id, dataset, request_kind, requested_start, requested_end, "
        f"attempted_at, completed_at, outcome, {column} AS failure "
        "FROM dataset_sync_attempts ORDER BY id"
    )
    return [dict(row) for row in await cursor.fetchall()]


async def _all_attempt_rows(db: aiosqlite.Connection) -> list[dict[str, Any]]:
    db.row_factory = aiosqlite.Row
    cursor = await db.execute("SELECT * FROM dataset_sync_attempts ORDER BY id")
    return [dict(row) for row in await cursor.fetchall()]


async def _columns(db: aiosqlite.Connection, table: str) -> set[str]:
    db.row_factory = aiosqlite.Row
    cursor = await db.execute(f"PRAGMA table_info({table})")
    return {row["name"] for row in await cursor.fetchall()}


async def _user_version(db: aiosqlite.Connection) -> int:
    row = await (await db.execute("PRAGMA user_version")).fetchone()
    assert row is not None
    return int(row[0])


async def _make_populated_v10(db: aiosqlite.Connection, *, legacy_column: bool) -> None:
    """Build a populated v10 database, optionally with the legacy column name."""
    await db.execute("PRAGMA foreign_keys = ON")
    await apply_initial_schema(db)
    await apply_v2_schema(db)
    await db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance, perceived_effort) VALUES "
        "(81, 'intervals', 'act-81', 'Run', '2026-08-11T06:00:00+00:00', "
        "3600, 10000.0, 8)"
    )
    await apply_v3_schema(db)
    await db.execute(
        "INSERT INTO dataset_sync_attempts (id, dataset, request_kind, "
        "requested_start, requested_end, attempted_at, completed_at, outcome, "
        "error_reason) VALUES "
        "(1, 'wellness', 'scheduled', '2026-08-01', '2026-08-10', "
        "'2026-08-10T05:00:00+00:00', '2026-08-10T05:01:00+00:00', 'clean', NULL)"
    )
    await db.execute(
        "INSERT INTO dataset_sync_attempts (id, dataset, request_kind, "
        "requested_start, requested_end, attempted_at, completed_at, outcome, "
        "error_reason) VALUES "
        "(2, 'activities', 'reimport', '2026-08-01', '2026-08-09', "
        "'2026-08-09T05:00:00+00:00', NULL, NULL, NULL)"
    )
    await db.execute(
        "INSERT INTO dataset_sync_attempts (id, dataset, request_kind, "
        "requested_start, requested_end, attempted_at, completed_at, outcome, "
        "error_reason) VALUES "
        "(3, 'activities', 'scheduled', '2026-08-01', '2026-08-10', "
        "'2026-08-11T05:00:00+00:00', '2026-08-11T05:01:00+00:00', 'failed', "
        "'provider_transport')"
    )
    if legacy_column:
        await db.execute(
            "ALTER TABLE dataset_sync_attempts RENAME COLUMN error_reason TO error_summary"
        )
    await apply_v4_schema(db)
    await apply_v5_schema(db)
    await apply_v6_schema(db)
    await apply_v7_schema(db)
    await apply_v8_schema(db)
    await apply_v9_schema(db)
    await apply_v10_schema(db)
    await db.execute("PRAGMA user_version = 10")
    await db.commit()


async def _legacy_v10_snapshot(db: aiosqlite.Connection) -> dict[str, Any]:
    return {
        "columns": await _columns(db, "dataset_sync_attempts"),
        "rows": await _attempt_rows(db, column="error_summary"),
    }


async def _normal_v10_snapshot(db: aiosqlite.Connection) -> dict[str, Any]:
    return {
        "columns": await _columns(db, "dataset_sync_attempts"),
        "rows": await _attempt_rows(db, column="error_reason"),
    }


@pytest.mark.asyncio
async def test_v11_renames_legacy_column_and_preserves_attempt_rows(db_path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await _make_populated_v10(db, legacy_column=True)
        before = await _legacy_v10_snapshot(db)

        await run_migrations(db)

        assert await _user_version(db) == SCHEMA_VERSION
        columns = await _columns(db, "dataset_sync_attempts")
        assert "error_reason" in columns
        assert "error_summary" not in columns
        assert await _attempt_rows(db) == before["rows"]
        assert await (await db.execute("PRAGMA foreign_key_check")).fetchall() == []
        integrity = await (await db.execute("PRAGMA integrity_check")).fetchone()
        assert integrity is not None and integrity[0] == "ok"


@pytest.mark.asyncio
async def test_v11_normal_error_reason_column_is_unchanged(db_path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await _make_populated_v10(db, legacy_column=False)
        before = await _normal_v10_snapshot(db)

        await run_migrations(db)

        assert await _user_version(db) == SCHEMA_VERSION
        assert await _columns(db, "dataset_sync_attempts") == before["columns"]
        assert await _attempt_rows(db) == before["rows"]
        assert await (await db.execute("PRAGMA foreign_key_check")).fetchall() == []
        integrity = await (await db.execute("PRAGMA integrity_check")).fetchone()
        assert integrity is not None and integrity[0] == "ok"


@pytest.mark.asyncio
async def test_v11_both_columns_fail_loud_and_change_nothing(db_path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await _make_populated_v10(db, legacy_column=False)
        await db.execute("ALTER TABLE dataset_sync_attempts ADD COLUMN error_summary TEXT")
        await db.commit()
        before_columns = await _columns(db, "dataset_sync_attempts")
        before_rows = await _all_attempt_rows(db)

        with pytest.raises(SchemaRepairError, match="error_summary"):
            await run_migrations(db)

        assert await _user_version(db) == 10
        assert await _columns(db, "dataset_sync_attempts") == before_columns
        assert await _all_attempt_rows(db) == before_rows


@pytest.mark.asyncio
async def test_v11_missing_failure_columns_fail_loud_and_change_nothing(db_path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await _make_populated_v10(db, legacy_column=False)
        await db.execute("ALTER TABLE dataset_sync_attempts DROP COLUMN error_reason")
        await db.commit()
        before_columns = await _columns(db, "dataset_sync_attempts")
        before_rows = await _all_attempt_rows(db)

        with pytest.raises(SchemaRepairError, match="error_reason"):
            await run_migrations(db)

        assert await _user_version(db) == 10
        assert await _columns(db, "dataset_sync_attempts") == before_columns
        assert await _all_attempt_rows(db) == before_rows


@pytest.mark.asyncio
async def test_v11_rejects_non_ascii_lookalike_column(db_path) -> None:
    """SQLite compares identifiers ASCII-only; Unicode folding must not match."""
    async with aiosqlite.connect(db_path) as db:
        await _make_populated_v10(db, legacy_column=True)
        await db.execute(
            'ALTER TABLE dataset_sync_attempts RENAME COLUMN error_summary TO "error_\u017fummary"'
        )
        await db.commit()
        before_columns = await _columns(db, "dataset_sync_attempts")
        before_rows = await _all_attempt_rows(db)
        assert "error_\u017fummary" in before_columns

        with pytest.raises(SchemaRepairError, match="neither"):
            await run_migrations(db)

        assert await _user_version(db) == 10
        assert await _columns(db, "dataset_sync_attempts") == before_columns
        assert await _all_attempt_rows(db) == before_rows


@pytest.mark.asyncio
async def test_v11_migration_is_idempotent(db_path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await _make_populated_v10(db, legacy_column=True)
        await run_migrations(db)
        await run_migrations(db)

        assert await _user_version(db) == SCHEMA_VERSION
        assert "error_reason" in await _columns(db, "dataset_sync_attempts")


@pytest.mark.asyncio
async def test_failed_v11_step_rolls_back_rename_and_version(
    db_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with aiosqlite.connect(db_path) as db:
        await _make_populated_v10(db, legacy_column=True)
        before = await _legacy_v10_snapshot(db)

        from pacebase.adapters.sqlite import schema_v11

        async def failing_apply(db_conn: aiosqlite.Connection) -> None:
            await db_conn.execute(
                "ALTER TABLE dataset_sync_attempts RENAME COLUMN error_summary TO error_reason"
            )
            raise RuntimeError("simulated v11 migration failure")

        monkeypatch.setattr(schema_v11, "apply_v11_schema", failing_apply)

        with pytest.raises(RuntimeError, match="simulated v11 migration failure"):
            await run_migrations(db)

        assert await _user_version(db) == 10
        assert await _legacy_v10_snapshot(db) == before

        monkeypatch.undo()
        await run_migrations(db)
        assert await _user_version(db) == SCHEMA_VERSION
        assert await _attempt_rows(db) == before["rows"]


@pytest.mark.asyncio
async def test_v11_renames_case_variant_legacy_column(db_path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await _make_populated_v10(db, legacy_column=True)
        await db.execute(
            'ALTER TABLE dataset_sync_attempts RENAME COLUMN error_summary TO "Error_Summary"'
        )
        await db.commit()
        before_rows = await _attempt_rows(db, column='"Error_Summary"')

        await run_migrations(db)

        assert await _user_version(db) == SCHEMA_VERSION
        columns = await _columns(db, "dataset_sync_attempts")
        assert "error_reason" in columns
        assert "error_summary" not in {name.casefold() for name in columns}
        assert await _attempt_rows(db) == before_rows


@pytest.mark.asyncio
async def test_v11_accepts_case_variant_error_reason_without_rename(db_path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await _make_populated_v10(db, legacy_column=False)
        await db.execute(
            'ALTER TABLE dataset_sync_attempts RENAME COLUMN error_reason TO "ERROR_REASON"'
        )
        await db.commit()
        before_rows = await _attempt_rows(db, column='"ERROR_REASON"')

        await run_migrations(db)

        assert await _user_version(db) == SCHEMA_VERSION
        assert "ERROR_REASON" in await _columns(db, "dataset_sync_attempts")
        assert await _attempt_rows(db) == before_rows
        repository = SQLiteRepository(db)
        attempt = await repository.latest_dataset_attempt("activities")
        assert attempt is not None
        assert attempt.error_reason == "provider_transport"


@pytest.mark.asyncio
async def test_concurrent_starters_migrate_legacy_v10_once(
    db_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two simultaneous starters both succeed; only one applies the rename."""
    async with aiosqlite.connect(db_path) as setup_db:
        await _make_populated_v10(setup_db, legacy_column=True)
        before_rows = await _attempt_rows(setup_db, column="error_summary")

    from pacebase.adapters.sqlite import schema_v11

    blocked = asyncio.Event()
    release = asyncio.Event()
    original_apply = schema_v11.apply_v11_schema
    calls = 0

    async def paused_apply(db_conn: aiosqlite.Connection) -> None:
        nonlocal calls
        calls += 1
        blocked.set()
        await release.wait()
        await original_apply(db_conn)

    monkeypatch.setattr(schema_v11, "apply_v11_schema", paused_apply)

    async with open_database(db_path) as first_db, open_database(db_path) as second_db:
        first = asyncio.create_task(run_migrations(first_db))
        await asyncio.wait_for(blocked.wait(), timeout=5.0)

        second = asyncio.create_task(run_migrations(second_db))
        await asyncio.sleep(0.1)
        assert not first.done()
        assert not second.done()

        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=10.0)

    assert calls == 1
    async with aiosqlite.connect(db_path) as db:
        assert await _user_version(db) == SCHEMA_VERSION
        columns = await _columns(db, "dataset_sync_attempts")
        assert "error_reason" in columns
        assert "error_summary" not in columns
        assert await _attempt_rows(db) == before_rows
        assert await (await db.execute("PRAGMA foreign_key_check")).fetchall() == []
        integrity = await (await db.execute("PRAGMA integrity_check")).fetchone()
        assert integrity is not None and integrity[0] == "ok"


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by migration read tests")


class _FixedClock:
    def now(self, tz: ZoneInfo | None = None) -> datetime:
        value = datetime.combine(AS_OF, datetime.min.time(), tzinfo=UTC)
        return value.astimezone(tz) if tz is not None else value


async def _invoke(server: Any, name: str, **kwargs: Any) -> dict[str, Any]:
    for tool in await server._inner.list_tools():
        if tool.name == name:
            result = await tool.run(kwargs)
            assert result.structured_content is not None
            return result.structured_content
    raise AssertionError(f"tool {name!r} not registered")


@pytest.mark.asyncio
async def test_data_quality_mcp_read_after_legacy_migration(db_path) -> None:
    async with aiosqlite.connect(db_path) as setup_db:
        await _make_populated_v10(setup_db, legacy_column=True)

    async with open_database(db_path) as db:
        await run_migrations(db)
        repository = SQLiteRepository(db)
        server = create_server(QueryService(repository=repository, tz=UTC_ZONE))

        payload = await _invoke(server, "get_data_quality", as_of=AS_OF.isoformat())

    operational = payload["operational"]["activities"]
    assert operational["last_attempt"]["error_reason"] == "provider_transport"
    assert operational["last_attempt"]["outcome"] == "failed"


@pytest.mark.asyncio
async def test_coaching_context_mcp_read_after_legacy_migration(db_path) -> None:
    async with aiosqlite.connect(db_path) as setup_db:
        await _make_populated_v10(setup_db, legacy_column=True)

    async with open_database(db_path) as db:
        await run_migrations(db)
        repository = SQLiteRepository(db)
        query = QueryService(repository=repository, tz=UTC_ZONE)
        planning = PlanningService(
            repository=repository,
            gpx_parser=_NoGpxParser(),
            tz=UTC_ZONE,
            clock=_FixedClock(),
            progress_source=query,
        )
        adherence = PlanAdherenceService(
            planning_service=planning,
            query_service=query,
            tz=UTC_ZONE,
        )
        context = CoachingContextService(
            planning_service=planning,
            query_service=query,
            plan_adherence_service=adherence,
            activity_feedback_service=None,
            tz=UTC_ZONE,
        )
        server = create_server(
            query,
            planning_service=planning,
            plan_adherence_service=adherence,
            coaching_context_service=context,
        )

        payload = await _invoke(
            server, "get_coaching_context", target_date=AS_OF.isoformat(), scope="daily"
        )

    assert payload["schema_version"] == "3.0"
    assert payload["scope"] == "daily"
    assert "data_quality" not in payload["missing"]
    quality = payload["data_quality"]
    assert quality is not None
    assert quality["operational"]["activities"]["status"] == "failed"
    assert quality["operational"]["wellness"]["status"] == "clean"
