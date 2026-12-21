"""Current-version schema drift and narrow plan-revision repair tests.

A database can advertise ``user_version = 14`` while the ``plan_revisions``
table is missing a legacy column. Startup must validate the canonical v8 shape
before serving a version-current database, add only demonstrably safe missing
columns inside one write transaction, and refuse ambiguous audit history.

Every database is an isolated temporary file; no live athlete database,
backup or credential is read.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from pacebase.adapters.sqlite import plan_revisions_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    SCHEMA_VERSION,
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v8 import (  # type: ignore[import-untyped]
    V8_SCHEMA_STATEMENTS,
)
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    PlanWeek,
    TrainingPlan,
)
from pacebase.domain.errors import (  # type: ignore[import-untyped]
    ConflictError,
    SchemaRepairError,
)

_CREATED_AT = "2026-09-01T08:00:00+00:00"
_CANONICAL_TABLE_SQL = next(
    statement for statement in V8_SCHEMA_STATEMENTS if "CREATE TABLE plan_revisions" in statement
)

_FULL_REVISION_COLUMNS = (
    "id, plan_id, revision, base_version, version, reason, actor, source, "
    "created_at, idempotency_key, request_fingerprint, snapshot_json, diff_json, "
    "warnings_json"
)


async def _make_populated_v14(
    db_path: Path,
    *,
    with_revision: bool = True,
    idempotency_key: str | None = "rev-key-1",
    request_fingerprint: str | None = "rev-fingerprint-1",
) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await db.execute(
            "INSERT INTO plans (id, title, description, status, version, "
            "structure_version, audited, current_revision, created_at, updated_at) "
            "VALUES (21, 'Drifted plan', 'Base', 'active', 1, 2, 1, 1, ?, ?)",
            (_CREATED_AT, _CREATED_AT),
        )
        if with_revision:
            await db.execute(
                "INSERT INTO plan_revisions (id, plan_id, revision, base_version, "
                "version, reason, actor, source, created_at, idempotency_key, "
                "request_fingerprint, snapshot_json, diff_json, warnings_json) "
                "VALUES (71, 21, 1, 0, 1, 'Initial plan', 'coach', 'manual', ?, ?, ?, "
                "'{\"plan\":21}', '{\"weeks\":[]}', '[\"historical\"]')",
                (_CREATED_AT, idempotency_key, request_fingerprint),
            )
        await db.commit()


def _rows(path: Path, sql: str, parameters: tuple[object, ...] = ()) -> list[dict[str, Any]]:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(sql, parameters).fetchall()]
    finally:
        connection.close()


def _columns(path: Path, table: str) -> set[str]:
    return {str(row["name"]) for row in _rows(path, f"PRAGMA table_info({table})")}


def _version(path: Path) -> int:
    return int(_rows(path, "PRAGMA user_version")[0]["user_version"])


def _full_revisions(path: Path) -> list[dict[str, Any]]:
    return _rows(path, f"SELECT {_FULL_REVISION_COLUMNS} FROM plan_revisions ORDER BY id")


async def _drop_columns(db_path: Path, *columns: str) -> None:
    async with aiosqlite.connect(db_path) as db:
        for column in columns:
            await db.execute(f'ALTER TABLE plan_revisions DROP COLUMN "{column}"')
        await db.commit()


async def _drop_index(db_path: Path, index: str) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute(f'DROP INDEX "{index}"')
        await db.commit()


async def _rebuild_plan_revisions(db_path: Path, table_sql: str) -> None:
    """Replace the revision table with a drifted definition, preserving rows."""
    rebuilt_sql = table_sql.replace(
        "CREATE TABLE plan_revisions", "CREATE TABLE plan_revisions_rebuilt", 1
    )
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = OFF")
        await db.execute(rebuilt_sql)
        await db.execute("INSERT INTO plan_revisions_rebuilt SELECT * FROM plan_revisions")
        await db.execute("DROP TABLE plan_revisions")
        await db.execute("ALTER TABLE plan_revisions_rebuilt RENAME TO plan_revisions")
        await db.execute(
            "CREATE INDEX idx_plan_revisions_plan ON plan_revisions(plan_id, revision DESC)"
        )
        await db.execute(
            "CREATE INDEX idx_plan_revisions_created ON plan_revisions(plan_id, created_at)"
        )
        await db.commit()
        await db.execute("PRAGMA foreign_keys = ON")


def _assert_integrity(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_empty_revision_table_missing_warnings_json_is_repaired_idempotently(
    db_path: Path,
) -> None:
    await _make_populated_v14(db_path, with_revision=False)
    await _drop_columns(db_path, "warnings_json")
    assert "warnings_json" not in _columns(db_path, "plan_revisions")

    async with open_database(db_path) as db:
        await run_migrations(db)
        await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert "warnings_json" in _columns(db_path, "plan_revisions")
    assert _full_revisions(db_path) == []
    _assert_integrity(db_path)


@pytest.mark.asyncio
async def test_populated_revision_table_missing_warnings_json_fails_closed(
    db_path: Path,
) -> None:
    await _make_populated_v14(db_path)
    await _drop_columns(db_path, "warnings_json")
    before_rows = _rows(
        db_path,
        "SELECT id, plan_id, revision, base_version, version, reason, actor, "
        "source, created_at, idempotency_key, request_fingerprint, snapshot_json, "
        "diff_json FROM plan_revisions ORDER BY id",
    )

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="historical warnings"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert "warnings_json" not in _columns(db_path, "plan_revisions")
    assert (
        _rows(
            db_path,
            "SELECT id, plan_id, revision, base_version, version, reason, actor, "
            "source, created_at, idempotency_key, request_fingerprint, snapshot_json, "
            "diff_json FROM plan_revisions ORDER BY id",
        )
        == before_rows
    )


@pytest.mark.asyncio
async def test_other_missing_nullable_columns_are_added_without_invented_values(
    db_path: Path,
) -> None:
    await _make_populated_v14(db_path, idempotency_key=None, request_fingerprint=None)
    before = _full_revisions(db_path)
    await _drop_columns(
        db_path,
        "actor",
        "source",
        "request_fingerprint",
    )

    async with open_database(db_path) as db:
        await run_migrations(db)

    after = _full_revisions(db_path)
    assert _version(db_path) == SCHEMA_VERSION
    assert {"actor", "source", "request_fingerprint"} <= _columns(db_path, "plan_revisions")
    assert after == [
        {
            **before[0],
            "actor": None,
            "source": None,
            "request_fingerprint": None,
        }
    ]
    _assert_integrity(db_path)


@pytest.mark.asyncio
async def test_missing_fingerprint_with_keyed_revision_fails_and_changes_nothing(
    db_path: Path,
) -> None:
    await _make_populated_v14(db_path)
    await _drop_columns(db_path, "request_fingerprint")
    before_columns = _columns(db_path, "plan_revisions")
    before_rows = _rows(
        db_path,
        "SELECT id, plan_id, revision, base_version, version, reason, actor, "
        "source, created_at, idempotency_key, snapshot_json, diff_json "
        "FROM plan_revisions ORDER BY id",
    )

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="missing request_fingerprint"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _columns(db_path, "plan_revisions") == before_columns
    assert (
        _rows(
            db_path,
            "SELECT id, plan_id, revision, base_version, version, reason, actor, "
            "source, created_at, idempotency_key, snapshot_json, diff_json "
            "FROM plan_revisions ORDER BY id",
        )
        == before_rows
    )


@pytest.mark.asyncio
async def test_existing_null_fingerprint_for_keyed_revision_fails_closed(
    db_path: Path,
) -> None:
    await _make_populated_v14(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE plan_revisions SET request_fingerprint = NULL WHERE id = 71")
        await db.commit()
    before = _full_revisions(db_path)

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="without request fingerprints"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _full_revisions(db_path) == before


@pytest.mark.parametrize(
    ("drifted_sql", "message"),
    [
        (
            re.sub(r",\s*CHECK\(version >= base_version\)", "", _CANONICAL_TABLE_SQL),
            "CHECK",
        ),
        (
            re.sub(
                r",\s*UNIQUE\(plan_id, idempotency_key\)",
                "",
                _CANONICAL_TABLE_SQL,
            ),
            "UNIQUE",
        ),
        (
            _CANONICAL_TABLE_SQL.replace(" REFERENCES plans(id) ON DELETE CASCADE", ""),
            "foreign keys",
        ),
    ],
)
@pytest.mark.asyncio
async def test_malformed_constraints_fail_loudly(
    db_path: Path,
    drifted_sql: str,
    message: str,
) -> None:
    await _make_populated_v14(db_path)
    await _rebuild_plan_revisions(db_path, drifted_sql)
    before = _full_revisions(db_path)

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match=message):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _full_revisions(db_path) == before


@pytest.mark.asyncio
async def test_failed_repair_rolls_back_every_added_column(db_path: Path) -> None:
    await _make_populated_v14(db_path, with_revision=False)
    await _drop_columns(db_path, "warnings_json")
    await _drop_index(db_path, "idx_plan_revisions_created")
    before_columns = _columns(db_path, "plan_revisions")
    before_rows = _rows(
        db_path,
        "SELECT id, plan_id, revision, base_version, version, reason, actor, "
        "source, created_at, idempotency_key, request_fingerprint, snapshot_json, "
        "diff_json FROM plan_revisions ORDER BY id",
    )

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="idx_plan_revisions_created"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _columns(db_path, "plan_revisions") == before_columns
    assert "warnings_json" not in before_columns
    index_rows = _rows(
        db_path,
        "SELECT name FROM sqlite_master WHERE type = 'index' "
        "AND name = 'idx_plan_revisions_created'",
    )
    assert index_rows == []
    assert (
        _rows(
            db_path,
            "SELECT id, plan_id, revision, base_version, version, reason, actor, "
            "source, created_at, idempotency_key, request_fingerprint, snapshot_json, "
            "diff_json FROM plan_revisions ORDER BY id",
        )
        == before_rows
    )


@pytest.mark.asyncio
async def test_concurrent_starters_repair_once_and_both_validate(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _make_populated_v14(db_path)
    before = _full_revisions(db_path)
    await _drop_columns(db_path, "actor")

    blocked = asyncio.Event()
    release = asyncio.Event()
    repair_calls = 0
    original_repair = plan_revisions_schema.repair_plan_revisions_shape

    async def paused_repair(db: aiosqlite.Connection) -> None:
        nonlocal repair_calls
        repair_calls += 1
        blocked.set()
        await release.wait()
        await original_repair(db)

    monkeypatch.setattr(plan_revisions_schema, "repair_plan_revisions_shape", paused_repair)

    async with open_database(db_path) as first_db, open_database(db_path) as second_db:
        first = asyncio.create_task(run_migrations(first_db))
        await asyncio.wait_for(blocked.wait(), timeout=5.0)

        second = asyncio.create_task(run_migrations(second_db))
        await asyncio.sleep(0.1)
        assert not first.done()
        assert not second.done()

        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=10.0)

    assert repair_calls == 1
    assert _version(db_path) == SCHEMA_VERSION
    assert _full_revisions(db_path) == [{**before[0], "actor": None}]
    _assert_integrity(db_path)


@pytest.mark.asyncio
async def test_revision_writes_and_idempotent_retries_work_after_repair(
    db_path: Path,
) -> None:
    await _make_populated_v14(db_path, with_revision=False)
    await _drop_columns(db_path, "warnings_json")

    async with open_database(db_path) as db:
        await run_migrations(db)
        repository = SQLiteRepository(db)
        created = await repository.create_plan_v2(
            TrainingPlan(
                title="Post-repair plan",
                weeks=[PlanWeek(week_start=date(2026, 9, 7))],
            )
        )
        assert created.id is not None
        revision = await repository.apply_plan_revision(
            created,
            expected_version=created.version,
            reason="Post-repair revision",
            actor="coach",
            source="test",
            idempotency_key="retry-key",
            request_fingerprint="fingerprint-1",
            changes=[],
        )
        replay = await repository.apply_plan_revision(
            created,
            expected_version=created.version,
            reason="Post-repair revision",
            actor="coach",
            source="test",
            idempotency_key="retry-key",
            request_fingerprint="fingerprint-1",
            changes=[],
        )
        with pytest.raises(ConflictError):
            await repository.apply_plan_revision(
                created,
                expected_version=created.version,
                reason="Post-repair revision",
                actor="coach",
                source="test",
                idempotency_key="retry-key",
                request_fingerprint="different-fingerprint",
                changes=[],
            )
        revisions = await repository.list_plan_revisions(created.id)

    assert replay.idempotent_replay is True
    assert replay.id == revision.id
    assert revision.warnings == []
    assert len(revisions) == 2
