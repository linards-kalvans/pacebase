"""Current-version drift in activity feedback and race-result constraints.

Synthetic fixtures exercise the two backup-only observations without reading a
live or backup database:

* an older ``activity_feedback`` table without ``perceived_difficulty``,
  ``enjoyment`` and ``discomfort_notes`` and with a stricter RPE-or-notes CHECK;
* a v14 ``race_results`` table still carrying the v12 activity uniqueness index
  that includes retracted rows.

Known legacy shapes are repaired inside the startup transaction. Unknown
constraint definitions fail closed without changing the schema or rows.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from pacebase.adapters.sqlite import activity_feedback_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    SCHEMA_VERSION,
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v9 import (  # type: ignore[import-untyped]
    V9_SCHEMA_STATEMENTS,
)
from pacebase.domain.activity_feedback import ActivityFeedback  # type: ignore[import-untyped]
from pacebase.domain.errors import (  # type: ignore[import-untyped]
    ConflictError,
    SchemaRepairError,
)

_CREATED_AT = "2026-09-01T08:00:00+00:00"
_FEEDBACK_COMMON_COLUMNS = (
    "id, activity_source, external_activity_id, planned_workout_id, is_untracked, "
    "session_rpe, notes, created_at, updated_at"
)
_FEEDBACK_INDEX_STATEMENTS = tuple(
    statement
    for statement in V9_SCHEMA_STATEMENTS
    if "CREATE" in statement
    and "INDEX idx_activity_feedback" in statement
    and "idempotency" not in statement
)

_LEGACY_FEEDBACK_TABLE_SQL = """
CREATE TABLE activity_feedback_legacy (
    id                  INTEGER PRIMARY KEY,
    activity_source     TEXT,
    external_activity_id TEXT,
    planned_workout_id  INTEGER,
    is_untracked        INTEGER NOT NULL DEFAULT 0
        CHECK(is_untracked IN (0, 1)),
    session_rpe         INTEGER CHECK(
        session_rpe IS NULL OR session_rpe BETWEEN 0 AND 10
    ),
    notes               TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    CHECK(
        (activity_source IS NOT NULL AND external_activity_id IS NOT NULL)
        OR (is_untracked = 1 AND planned_workout_id IS NOT NULL)
    ),
    CHECK(
        is_untracked = 0
        OR (activity_source IS NULL AND external_activity_id IS NULL)
    ),
    CHECK(
        session_rpe IS NOT NULL
        OR (notes IS NOT NULL AND length(trim(notes)) > 0)
    )
)
"""


async def _make_populated_v14(db_path: Path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await db.execute(
            "INSERT INTO goals (id, event, target_date, distance_m, ascent_m, "
            "status, created_at, updated_at) VALUES "
            "(1, 'Autumn 10k', '2026-10-04', 10000.0, 50.0, 'active', ?, ?)",
            (_CREATED_AT, _CREATED_AT),
        )
        await db.execute(
            "INSERT INTO race_results (id, goal_id, activity_source, "
            "external_activity_id, completion_status, elapsed_time_s, source, "
            "recorded_at, is_primary, created_at, updated_at) VALUES "
            "(1, 1, 'intervals', 'act-1', 'finished', 3000, 'manual', ?, 1, ?, ?)",
            (_CREATED_AT, _CREATED_AT, _CREATED_AT),
        )
        await db.execute(
            "INSERT INTO activity_feedback (id, activity_source, "
            "external_activity_id, planned_workout_id, is_untracked, session_rpe, "
            "notes, created_at, updated_at) VALUES "
            "(1, 'intervals', 'act-1', NULL, 0, 7, 'felt strong', ?, ?)",
            (_CREATED_AT, _CREATED_AT),
        )
        await db.commit()


async def _replace_feedback_with_legacy(
    db_path: Path,
    *,
    content_check: str | None = None,
    extra_check: str | None = None,
) -> None:
    default_content_check = (
        "CHECK(\n        session_rpe IS NOT NULL\n"
        "        OR (notes IS NOT NULL AND length(trim(notes)) > 0)\n    )"
    )
    table_sql = _LEGACY_FEEDBACK_TABLE_SQL
    effective_content_check = content_check or default_content_check
    table_sql = table_sql.replace(default_content_check, effective_content_check)
    if extra_check is not None:
        table_sql = table_sql.replace(
            effective_content_check,
            f"{effective_content_check},\n    {extra_check}",
        )
    async with aiosqlite.connect(db_path) as db:
        await db.execute(table_sql)
        await db.execute(
            f"INSERT INTO activity_feedback_legacy ({_FEEDBACK_COMMON_COLUMNS}) "
            f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback"
        )
        await db.execute("DROP TABLE activity_feedback")
        await db.execute("ALTER TABLE activity_feedback_legacy RENAME TO activity_feedback")
        for statement in _FEEDBACK_INDEX_STATEMENTS:
            await db.execute(statement)
        await db.commit()


async def _replace_race_index_with_legacy(db_path: Path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("DROP INDEX idx_race_results_activity")
        await db.execute(
            "CREATE UNIQUE INDEX idx_race_results_activity "
            "ON race_results(goal_id, activity_source, external_activity_id) "
            "WHERE activity_source IS NOT NULL"
        )
        await db.commit()


async def _replace_race_index_with_unknown(db_path: Path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("DROP INDEX idx_race_results_activity")
        await db.execute(
            "CREATE UNIQUE INDEX idx_race_results_activity "
            "ON race_results(goal_id, activity_source, external_activity_id) "
            "WHERE activity_source IS NOT NULL OR invalidation_reason IS NOT NULL"
        )
        await db.commit()


async def _replace_invalidated_column_definition(db_path: Path, definition: str) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = OFF")
        table_row = await (
            await db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='race_results'"
            )
        ).fetchone()
        assert table_row is not None and table_row[0] is not None
        table_sql = str(table_row[0]).replace(
            "invalidated_at TEXT", f"invalidated_at {definition}", 1
        )
        rebuilt_sql = table_sql.replace(
            "CREATE TABLE race_results", "CREATE TABLE race_results_rebuilt", 1
        )
        index_rows = await (
            await db.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND tbl_name='race_results' AND sql IS NOT NULL"
            )
        ).fetchall()
        await db.execute(rebuilt_sql)
        if "NOT NULL" in definition.upper():
            await db.execute(
                "UPDATE race_results SET invalidated_at = ? WHERE invalidated_at IS NULL",
                (_CREATED_AT,),
            )
        await db.execute("INSERT INTO race_results_rebuilt SELECT * FROM race_results")
        await db.execute("DROP TABLE race_results")
        await db.execute("ALTER TABLE race_results_rebuilt RENAME TO race_results")
        for (index_sql_text,) in index_rows:
            await db.execute(str(index_sql_text))
        await db.commit()
        await db.execute("PRAGMA foreign_keys = ON")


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


def _table_sql(path: Path, table: str) -> str:
    return str(
        _rows(path, "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,))[0][
            "sql"
        ]
    )


def _index_sql(path: Path, index: str) -> str:
    rows = _rows(
        path,
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
        (index,),
    )
    assert rows
    return str(rows[0]["sql"])


def _assert_integrity(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_known_legacy_feedback_table_is_rebuilt_to_canonical(db_path: Path) -> None:
    await _make_populated_v14(db_path)
    before = _rows(
        db_path,
        f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
    )
    await _replace_feedback_with_legacy(db_path)
    assert "perceived_difficulty" not in _columns(db_path, "activity_feedback")
    assert "enjoyment" not in _columns(db_path, "activity_feedback")
    assert "discomfort_notes" not in _columns(db_path, "activity_feedback")

    async with open_database(db_path) as db:
        await run_migrations(db)
        await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert {
        "perceived_difficulty",
        "enjoyment",
        "discomfort_notes",
    } <= _columns(db_path, "activity_feedback")
    assert (
        _rows(
            db_path,
            f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
        )
        == before
    )
    normalized = "".join(_table_sql(db_path, "activity_feedback").upper().split())
    assert "PERCEIVED_DIFFICULTYISNOTNULL" in normalized
    assert "ENJOYMENTISNOTNULL" in normalized
    assert "DISCOMFORT_NOTESISNOTNULL" in normalized
    _assert_integrity(db_path)

    # The rebuilt canonical CHECK accepts feedback expressed through the new
    # fields alone, which the older RPE-or-notes constraint rejected.
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute(
            "INSERT INTO activity_feedback (activity_source, external_activity_id, "
            "is_untracked, perceived_difficulty, created_at, updated_at) VALUES "
            "('intervals', 'act-2', 0, 4, ?, ?)",
            (_CREATED_AT, _CREATED_AT),
        )
        await db.commit()
        rows = await (
            await db.execute(
                "SELECT session_rpe, perceived_difficulty, notes FROM activity_feedback ORDER BY id"
            )
        ).fetchall()

    assert [tuple(row) for row in rows] == [(7, None, "felt strong"), (None, 4, None)]


@pytest.mark.asyncio
async def test_feedback_rebuild_preserves_idempotency_ledger_and_retry(db_path: Path) -> None:
    await _make_populated_v14(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO activity_feedback_idempotency (idempotency_key, "
            "request_fingerprint, feedback_id, created_at) VALUES (?, ?, ?, ?)",
            ("fb-key-1", "fb-fp-1", 1, _CREATED_AT),
        )
        await db.commit()
    before_ledger = _rows(
        db_path,
        "SELECT idempotency_key, request_fingerprint, feedback_id, created_at "
        "FROM activity_feedback_idempotency ORDER BY idempotency_key",
    )
    await _replace_feedback_with_legacy(db_path)

    async with open_database(db_path) as db:
        await run_migrations(db)
        repository = SQLiteRepository(db)
        replay = await repository.save_activity_feedback(
            ActivityFeedback(
                activity_source="intervals",
                external_activity_id="act-1",
                session_rpe=5,
            ),
            idempotency_key="fb-key-1",
            request_fingerprint="fb-fp-1",
        )
        with pytest.raises(ConflictError):
            await repository.save_activity_feedback(
                ActivityFeedback(
                    activity_source="intervals",
                    external_activity_id="act-1",
                    session_rpe=5,
                ),
                idempotency_key="fb-key-1",
                request_fingerprint="different-fingerprint",
            )

    assert replay.feedback.id == 1
    assert replay.feedback.notes == "felt strong"
    assert (
        _rows(
            db_path,
            "SELECT idempotency_key, request_fingerprint, feedback_id, created_at "
            "FROM activity_feedback_idempotency ORDER BY idempotency_key",
        )
        == before_ledger
    )


@pytest.mark.asyncio
async def test_unknown_feedback_constraint_fails_closed_without_changes(
    db_path: Path,
) -> None:
    await _make_populated_v14(db_path)
    await _replace_feedback_with_legacy(
        db_path,
        content_check="CHECK(session_rpe IS NOT NULL)",
    )
    before_columns = _columns(db_path, "activity_feedback")
    before_rows = _rows(
        db_path,
        f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
    )
    before_index_sql = _index_sql(db_path, "idx_activity_feedback_identity")

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="unrecognized constraint shape"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _columns(db_path, "activity_feedback") == before_columns
    assert (
        _rows(
            db_path,
            f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
        )
        == before_rows
    )
    assert _index_sql(db_path, "idx_activity_feedback_identity") == before_index_sql


@pytest.mark.asyncio
async def test_legacy_race_activity_index_is_replaced_with_live_row_partial_index(
    db_path: Path,
) -> None:
    await _make_populated_v14(db_path)
    await _replace_race_index_with_legacy(db_path)
    legacy_sql = _index_sql(db_path, "idx_race_results_activity")
    assert "invalidated_at" not in legacy_sql

    async with open_database(db_path) as db:
        await run_migrations(db)
        await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    repaired_sql = _index_sql(db_path, "idx_race_results_activity")
    assert "invalidated_at IS NULL" in repaired_sql
    _assert_integrity(db_path)

    # A retracted identity can be re-linked by a corrected result now that the
    # uniqueness constraint covers live rows only.
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute(
            "UPDATE race_results SET invalidated_at = ?, invalidation_reason = ? WHERE id = 1",
            (_CREATED_AT, "duplicate entry"),
        )
        await db.execute(
            "INSERT INTO race_results (goal_id, activity_source, external_activity_id, "
            "completion_status, elapsed_time_s, source, recorded_at, is_primary, "
            "created_at, updated_at) VALUES "
            "(1, 'intervals', 'act-1', 'finished', 3100, 'manual', ?, 0, ?, ?)",
            (_CREATED_AT, _CREATED_AT, _CREATED_AT),
        )
        await db.commit()
        rows = await (
            await db.execute("SELECT id, invalidated_at FROM race_results ORDER BY id")
        ).fetchall()

    assert [tuple(row) for row in rows] == [(1, _CREATED_AT), (2, None)]


@pytest.mark.asyncio
async def test_unknown_race_index_fails_closed_without_changes(db_path: Path) -> None:
    await _make_populated_v14(db_path)
    await _replace_race_index_with_unknown(db_path)
    before_sql = _index_sql(db_path, "idx_race_results_activity")
    before_rows = _rows(db_path, "SELECT * FROM race_results ORDER BY id")

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="unrecognized definition"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _index_sql(db_path, "idx_race_results_activity") == before_sql
    assert _rows(db_path, "SELECT * FROM race_results ORDER BY id") == before_rows


@pytest.mark.asyncio
async def test_legacy_feedback_with_extra_check_is_not_rebuilt(db_path: Path) -> None:
    await _make_populated_v14(db_path)
    await _replace_feedback_with_legacy(
        db_path,
        extra_check="CHECK(planned_workout_id IS NULL OR planned_workout_id > 0)",
    )
    before_columns = _columns(db_path, "activity_feedback")
    before_rows = _rows(
        db_path,
        f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
    )

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="unrecognized constraint shape"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _columns(db_path, "activity_feedback") == before_columns
    assert (
        _rows(
            db_path,
            f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
        )
        == before_rows
    )


@pytest.mark.asyncio
async def test_inbound_foreign_key_prevents_feedback_rebuild_without_child_loss(
    db_path: Path,
) -> None:
    await _make_populated_v14(db_path)
    await _replace_feedback_with_legacy(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute(
            "CREATE TABLE feedback_child ("
            "id INTEGER PRIMARY KEY, "
            "feedback_id INTEGER NOT NULL REFERENCES activity_feedback(id) "
            "ON DELETE CASCADE)"
        )
        await db.execute("INSERT INTO feedback_child (id, feedback_id) VALUES (1, 1)")
        await db.commit()
    before_columns = _columns(db_path, "activity_feedback")
    before_feedback = _rows(
        db_path,
        f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
    )
    before_children = _rows(db_path, "SELECT id, feedback_id FROM feedback_child ORDER BY id")

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="references activity_feedback"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _columns(db_path, "activity_feedback") == before_columns
    assert (
        _rows(
            db_path,
            f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
        )
        == before_feedback
    )
    assert (
        _rows(db_path, "SELECT id, feedback_id FROM feedback_child ORDER BY id") == before_children
    )
    assert _rows(db_path, "PRAGMA foreign_key_check") == []


@pytest.mark.asyncio
async def test_triggers_referencing_feedback_prevent_rebuild(db_path: Path) -> None:
    await _make_populated_v14(db_path)
    await _replace_feedback_with_legacy(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "CREATE TRIGGER feedback_touch AFTER INSERT ON activity_feedback "
            "BEGIN UPDATE activity_feedback SET notes = notes WHERE id = NEW.id; END"
        )
        await db.execute(
            "CREATE TRIGGER goals_scan_feedback AFTER INSERT ON goals "
            "BEGIN SELECT COUNT(*) FROM activity_feedback; END"
        )
        await db.commit()
    before_columns = _columns(db_path, "activity_feedback")
    before_rows = _rows(
        db_path,
        f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
    )
    before_triggers = _rows(
        db_path,
        "SELECT name, tbl_name FROM sqlite_master WHERE type = 'trigger' ORDER BY name",
    )

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="trigger"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _columns(db_path, "activity_feedback") == before_columns
    assert (
        _rows(
            db_path,
            f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
        )
        == before_rows
    )
    assert (
        _rows(
            db_path,
            "SELECT name, tbl_name FROM sqlite_master WHERE type = 'trigger' ORDER BY name",
        )
        == before_triggers
    )


@pytest.mark.asyncio
async def test_invalid_feedback_content_fails_closed_before_rebuild(db_path: Path) -> None:
    await _make_populated_v14(db_path)
    await _replace_feedback_with_legacy(
        db_path,
        content_check="CHECK(session_rpe IS NOT NULL OR notes IS NOT NULL)",
    )
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO activity_feedback (activity_source, external_activity_id, "
            "is_untracked, session_rpe, notes, created_at, updated_at) VALUES "
            "('intervals', 'act-blank-note', 0, NULL, '', ?, ?)",
            (_CREATED_AT, _CREATED_AT),
        )
        await db.commit()
    before_columns = _columns(db_path, "activity_feedback")
    before_rows = _rows(
        db_path,
        f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
    )

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="would violate"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _columns(db_path, "activity_feedback") == before_columns
    assert (
        _rows(
            db_path,
            f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
        )
        == before_rows
    )


@pytest.mark.asyncio
async def test_feedback_rebuild_rolls_back_on_mid_rebuild_failure(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _make_populated_v14(db_path)
    await _replace_feedback_with_legacy(db_path)
    before_columns = _columns(db_path, "activity_feedback")
    before_rows = _rows(
        db_path,
        f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
    )

    async with open_database(db_path) as db:
        original_execute = db.execute

        async def failing_execute(sql: str, *args: object, **kwargs: object) -> object:
            if sql.lstrip().upper().startswith("INSERT INTO ACTIVITY_FEEDBACK_REBUILT"):
                raise RuntimeError("simulated feedback rebuild failure")
            return await original_execute(sql, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(db, "execute", failing_execute)
        with pytest.raises(RuntimeError, match="simulated feedback rebuild failure"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _columns(db_path, "activity_feedback") == before_columns
    assert (
        _rows(
            db_path,
            f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
        )
        == before_rows
    )
    assert (
        _rows(
            db_path,
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'activity_feedback_rebuilt'",
        )
        == []
    )


@pytest.mark.asyncio
async def test_concurrent_starters_rebuild_feedback_once(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _make_populated_v14(db_path)
    await _replace_feedback_with_legacy(db_path)
    before_rows = _rows(
        db_path,
        f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
    )
    blocked = asyncio.Event()
    release = asyncio.Event()
    repair_calls = 0
    original_repair = activity_feedback_schema.repair_activity_feedback_shape

    async def paused_repair(db: aiosqlite.Connection) -> None:
        nonlocal repair_calls
        repair_calls += 1
        blocked.set()
        await release.wait()
        await original_repair(db)

    monkeypatch.setattr(
        activity_feedback_schema,
        "repair_activity_feedback_shape",
        paused_repair,
    )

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
    assert {"perceived_difficulty", "enjoyment", "discomfort_notes"} <= _columns(
        db_path, "activity_feedback"
    )
    assert (
        _rows(
            db_path,
            f"SELECT {_FEEDBACK_COMMON_COLUMNS} FROM activity_feedback ORDER BY id",
        )
        == before_rows
    )


@pytest.mark.parametrize(
    "definition",
    ["INTEGER", "TEXT NOT NULL", "TEXT DEFAULT 'unknown'"],
)
@pytest.mark.parametrize("legacy_index", [False, True])
@pytest.mark.asyncio
async def test_malformed_invalidated_column_blocks_race_index_accept_and_repair(
    db_path: Path,
    definition: str,
    legacy_index: bool,
) -> None:
    await _make_populated_v14(db_path)
    await _replace_invalidated_column_definition(db_path, definition)
    if legacy_index:
        await _replace_race_index_with_legacy(db_path)
    before_table_sql = _table_sql(db_path, "race_results")
    before_index_sql = _index_sql(db_path, "idx_race_results_activity")
    before_rows = _rows(db_path, "SELECT * FROM race_results ORDER BY id")

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="invalidated_at"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _table_sql(db_path, "race_results") == before_table_sql
    assert _index_sql(db_path, "idx_race_results_activity") == before_index_sql
    assert _rows(db_path, "SELECT * FROM race_results ORDER BY id") == before_rows


@pytest.mark.asyncio
async def test_race_index_repair_rolls_back_on_integrity_failure(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _make_populated_v14(db_path)
    await _replace_race_index_with_legacy(db_path)
    before_sql = _index_sql(db_path, "idx_race_results_activity")
    before_rows = _rows(db_path, "SELECT * FROM race_results ORDER BY id")

    async with open_database(db_path) as db:
        original_execute = db.execute

        async def failing_execute(sql: str, *args: object, **kwargs: object) -> object:
            if (
                "CREATE UNIQUE INDEX idx_race_results_activity" in sql
                and "invalidated_at IS NULL" in sql
            ):
                raise sqlite3.IntegrityError("UNIQUE constraint failed")
            return await original_execute(sql, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(db, "execute", failing_execute)
        with pytest.raises(SchemaRepairError, match="duplicate live activity identities"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _index_sql(db_path, "idx_race_results_activity") == before_sql
    assert _rows(db_path, "SELECT * FROM race_results ORDER BY id") == before_rows
