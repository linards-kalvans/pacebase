"""Current-version and v13-to-v14 drift safety for subjective feelings.

A database can advertise the current schema version while ``subjective_feelings``
lacks ``AUTOINCREMENT``. Startup must refuse to serve that shape, repair only the
single recognized legacy definition inside one write transaction, and seed
``sqlite_sequence`` past every retained row and idempotency-ledger id. Ambiguous
ledger bindings, unknown constraints, indexes, triggers and foreign keys must
fail closed.

Every database is an isolated temporary file; no live athlete database, backup
or credential is read.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from pacebase.adapters.sqlite import subjective_feelings_schema  # type: ignore[import-untyped]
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
from pacebase.adapters.sqlite.schema_v6 import (  # type: ignore[import-untyped]
    V6_SCHEMA_STATEMENTS,
    apply_v6_schema,
)
from pacebase.adapters.sqlite.schema_v7 import apply_v7_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v8 import apply_v8_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v9 import apply_v9_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v10 import apply_v10_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v11 import apply_v11_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v12 import apply_v12_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v13 import apply_v13_schema  # type: ignore[import-untyped]
from pacebase.domain.entities import SubjectiveFeeling  # type: ignore[import-untyped]
from pacebase.domain.errors import (  # type: ignore[import-untyped]
    ConflictError,
    SchemaRepairError,
)

_CREATED_AT = "2026-08-11T20:00:00+00:00"
_OTHER_CREATED_AT = "2026-09-01T08:00:00+00:00"
_FEELING_COLUMNS = (
    "id, timestamp, energy, sleep_quality, soreness, stress, motivation, note, "
    "created_at, updated_at"
)
_LEDGER_COLUMNS = "idempotency_key, request_fingerprint, feeling_id, created_at"
_CANONICAL_CREATE = next(
    statement
    for statement in V6_SCHEMA_STATEMENTS
    if "CREATE TABLE subjective_feelings_new" in statement
)
_MIGRATIONS_THROUGH_V13 = (
    apply_initial_schema,
    apply_v2_schema,
    apply_v3_schema,
    apply_v4_schema,
    apply_v5_schema,
    apply_v6_schema,
    apply_v7_schema,
    apply_v8_schema,
    apply_v9_schema,
    apply_v10_schema,
    apply_v11_schema,
    apply_v12_schema,
    apply_v13_schema,
)


def _rows(path: Path, sql: str, parameters: tuple[object, ...] = ()) -> list[dict[str, Any]]:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(sql, parameters).fetchall()]
    finally:
        connection.close()


def _ddl(path: Path, table: str = "subjective_feelings") -> str:
    rows = _rows(path, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,))
    assert len(rows) == 1
    return str(rows[0]["sql"])


def _version(path: Path) -> int:
    return int(_rows(path, "PRAGMA user_version")[0]["user_version"])


def _sequence(path: Path) -> int | None:
    rows = _rows(path, "SELECT seq FROM sqlite_sequence WHERE name = 'subjective_feelings'")
    return None if not rows else int(rows[0]["seq"])


def _feelings(path: Path) -> list[dict[str, Any]]:
    return _rows(path, f"SELECT {_FEELING_COLUMNS} FROM subjective_feelings ORDER BY id")


def _ledger(path: Path) -> list[dict[str, Any]]:
    return _rows(
        path,
        f"SELECT {_LEDGER_COLUMNS} FROM subjective_feeling_idempotency ORDER BY idempotency_key",
    )


def _assert_integrity(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()


async def _make_v14_feelings(
    db_path: Path,
    *,
    feeling_id: int = 1,
    created_at: str = _CREATED_AT,
    with_ledger: bool = True,
    idempotency_key: str = "key-1",
    request_fingerprint: str = "fingerprint-1",
) -> None:
    async with aiosqlite.connect(db_path) as db:
        await run_migrations(db)
        await db.execute(
            "INSERT INTO subjective_feelings (id, timestamp, energy, created_at, "
            "updated_at) VALUES (?, ?, 4, ?, ?)",
            (feeling_id, created_at, created_at, created_at),
        )
        if with_ledger:
            await db.execute(
                "INSERT INTO subjective_feeling_idempotency (idempotency_key, "
                "request_fingerprint, feeling_id, created_at) VALUES (?, ?, ?, ?)",
                (idempotency_key, request_fingerprint, feeling_id, created_at),
            )
        await db.commit()


async def _make_v13_feelings(db_path: Path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        for apply in _MIGRATIONS_THROUGH_V13:
            await apply(db)
        await db.execute("PRAGMA user_version = 13")
        await db.execute(
            "INSERT INTO subjective_feelings (id, timestamp, energy, created_at, "
            "updated_at) VALUES (5, ?, 3, ?, ?)",
            (_CREATED_AT, _CREATED_AT, _CREATED_AT),
        )
        await db.execute(
            "INSERT INTO subjective_feeling_idempotency (idempotency_key, "
            "request_fingerprint, feeling_id, created_at) VALUES ('v13-key', "
            "'v13-fingerprint', 5, ?)",
            (_CREATED_AT,),
        )
        await db.commit()


def _drift_ddl(transform: Any = None) -> str:
    body = _CANONICAL_CREATE.replace(
        "CREATE TABLE subjective_feelings_new", "CREATE TABLE subjective_feelings_drift", 1
    ).replace("AUTOINCREMENT", "")
    return body if transform is None else transform(body)


async def _rebuild_feelings(db_path: Path, drifted_sql: str) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = OFF")
        await db.execute(drifted_sql)
        await db.execute(
            f"INSERT INTO subjective_feelings_drift ({_FEELING_COLUMNS}) "
            f"SELECT {_FEELING_COLUMNS} FROM subjective_feelings"
        )
        await db.execute("DROP TABLE subjective_feelings")
        await db.execute("ALTER TABLE subjective_feelings_drift RENAME TO subjective_feelings")
        await db.execute("CREATE INDEX idx_feelings_timestamp ON subjective_feelings(timestamp)")
        await db.commit()
        await db.execute("PRAGMA foreign_keys = ON")


async def _drift_feelings(db_path: Path) -> None:
    await _rebuild_feelings(db_path, _drift_ddl())


async def _rebuild_canonical_keeping_rows(db_path: Path) -> None:
    """Launder a drifted table back into the canonical DDL and adequate sequence."""
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = OFF")
        canonical_sql = _CANONICAL_CREATE.replace(
            "CREATE TABLE subjective_feelings_new",
            "CREATE TABLE subjective_feelings_canonical",
            1,
        )
        await db.execute(canonical_sql)
        await db.execute(
            f"INSERT INTO subjective_feelings_canonical ({_FEELING_COLUMNS}) "
            f"SELECT {_FEELING_COLUMNS} FROM subjective_feelings"
        )
        await db.execute("DROP TABLE subjective_feelings")
        await db.execute("ALTER TABLE subjective_feelings_canonical RENAME TO subjective_feelings")
        await db.execute("CREATE INDEX idx_feelings_timestamp ON subjective_feelings(timestamp)")
        cursor = await db.execute("SELECT COALESCE(MAX(id), 0) FROM subjective_feelings")
        row = await cursor.fetchone()
        max_row = int(row[0]) if row is not None else 0
        cursor = await db.execute(
            "SELECT COALESCE(MAX(feeling_id), 0) FROM subjective_feeling_idempotency"
        )
        row = await cursor.fetchone()
        max_ledger = int(row[0]) if row is not None else 0
        await db.execute("DELETE FROM sqlite_sequence WHERE name = 'subjective_feelings'")
        await db.execute(
            "INSERT INTO sqlite_sequence (name, seq) VALUES ('subjective_feelings', ?)",
            (max(max_row, max_ledger),),
        )
        await db.commit()
        await db.execute("PRAGMA foreign_keys = ON")


@pytest.mark.asyncio
async def test_empty_drifted_table_is_repaired_and_sequence_is_safe(db_path: Path) -> None:
    await _make_v14_feelings(db_path, with_ledger=False)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("DELETE FROM subjective_feelings")
        await db.commit()
    await _drift_feelings(db_path)
    assert "AUTOINCREMENT" not in _ddl(db_path)

    async with open_database(db_path) as db:
        await run_migrations(db)
        await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert "AUTOINCREMENT" in _ddl(db_path)
    assert _feelings(db_path) == []
    assert _ledger(db_path) == []
    assert _sequence(db_path) == 0
    _assert_integrity(db_path)


@pytest.mark.asyncio
async def test_populated_drifted_table_is_repaired_and_replay_stays_conflicting(
    db_path: Path,
) -> None:
    await _make_v14_feelings(db_path, feeling_id=1)
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO subjective_feelings (id, timestamp, energy, created_at, "
            "updated_at) VALUES (2, ?, 2, ?, ?)",
            (_CREATED_AT, _CREATED_AT, _CREATED_AT),
        )
        # The retained key now points at a deleted feeling. Repair may keep and
        # bound that id because no existing row claims the binding.
        await db.execute("DELETE FROM subjective_feelings WHERE id = 1")
        await db.commit()
    before_feelings = _feelings(db_path)
    before_ledger = _ledger(db_path)
    await _drift_feelings(db_path)
    assert "AUTOINCREMENT" not in _ddl(db_path)

    async with open_database(db_path) as db:
        await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert "AUTOINCREMENT" in _ddl(db_path)
    assert _feelings(db_path) == before_feelings
    assert _ledger(db_path) == before_ledger
    assert _sequence(db_path) == 2
    _assert_integrity(db_path)

    async with open_database(db_path) as db:
        repository = SQLiteRepository(db)
        await repository.delete_feeling(2)
        replacement = await repository.save_feeling(
            SubjectiveFeeling(
                timestamp=datetime.fromisoformat(_CREATED_AT),
                energy=2,
            )
        )
        assert replacement.id is not None and replacement.id > 2
        with pytest.raises(ConflictError, match="deleted"):
            await repository.save_feeling(
                SubjectiveFeeling(
                    timestamp=datetime.fromisoformat(_CREATED_AT),
                    energy=4,
                ),
                idempotency_key="key-1",
                request_fingerprint="fingerprint-1",
            )


@pytest.mark.asyncio
async def test_deleted_ledger_id_is_seeded_past_without_inventing_history(
    db_path: Path,
) -> None:
    await _make_v14_feelings(db_path, feeling_id=3)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("DELETE FROM subjective_feelings WHERE id = 3")
        await db.commit()
    await _drift_feelings(db_path)

    async with open_database(db_path) as db:
        await run_migrations(db)

    assert _feelings(db_path) == []
    assert len(_ledger(db_path)) == 1
    assert _sequence(db_path) == 3
    assert _version(db_path) == SCHEMA_VERSION
    _assert_integrity(db_path)

    async with open_database(db_path) as db:
        repository = SQLiteRepository(db)
        replacement = await repository.save_feeling(
            SubjectiveFeeling(timestamp=datetime.fromisoformat(_CREATED_AT), energy=2)
        )
        assert replacement.id is not None and replacement.id > 3
        with pytest.raises(ConflictError, match="deleted"):
            await repository.save_feeling(
                SubjectiveFeeling(timestamp=datetime.fromisoformat(_CREATED_AT), energy=4),
                idempotency_key="key-1",
                request_fingerprint="fingerprint-1",
            )


@pytest.mark.parametrize(
    ("replacement_created_at", "message"),
    [
        (_CREATED_AT, "no immutable evidence"),
        (_OTHER_CREATED_AT, "may have been reused"),
    ],
    ids=["same-timestamp", "different-timestamp"],
)
@pytest.mark.asyncio
async def test_retained_ledger_binding_to_existing_row_fails_closed(
    db_path: Path,
    replacement_created_at: str,
    message: str,
) -> None:
    await _make_v14_feelings(db_path, feeling_id=1)
    await _drift_feelings(db_path)
    async with aiosqlite.connect(db_path) as db:
        # Simulate the drift failure mode: deleting the only row lets a new
        # feeling reuse id 1. The replacement may even copy the original
        # timestamp; that is still not proof that the key created this row.
        await db.execute("DELETE FROM subjective_feelings WHERE id = 1")
        await db.execute(
            "INSERT INTO subjective_feelings (id, timestamp, energy, created_at, "
            "updated_at) VALUES (1, ?, 2, ?, ?)",
            (replacement_created_at, replacement_created_at, replacement_created_at),
        )
        await db.commit()
    before_ddl = _ddl(db_path)
    before_feelings = _feelings(db_path)
    before_ledger = _ledger(db_path)

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match=message):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _ddl(db_path) == before_ddl
    assert _feelings(db_path) == before_feelings
    assert _ledger(db_path) == before_ledger
    _assert_integrity(db_path)


@pytest.mark.asyncio
async def test_canonical_state_cannot_distinguish_pristine_from_laundered_binding(
    db_path: Path,
) -> None:
    """Document the residual limitation instead of inventing a trust marker.

    There is no durable provenance that separates a pristine canonical database
    from one externally rebuilt after an id reuse and re-seeded to look
    canonical. Both states below are observationally identical, including the
    ledger timestamp, so any startup check that rejects the laundered binding
    also rejects the legitimate one. This test records that limitation; it is
    not an approval of the laundered binding.
    """
    pristine = db_path.parent / "pristine.db"
    laundered = db_path.parent / "laundered.db"
    for path in (pristine, laundered):
        await _make_v14_feelings(path, feeling_id=1)

    await _drift_feelings(laundered)
    async with aiosqlite.connect(laundered) as db:
        await db.execute("DELETE FROM subjective_feelings WHERE id = 1")
        await db.execute(
            "INSERT INTO subjective_feelings (id, timestamp, energy, created_at, "
            "updated_at) VALUES (1, ?, 4, ?, ?)",
            (_CREATED_AT, _CREATED_AT, _CREATED_AT),
        )
        await db.commit()
    await _rebuild_canonical_keeping_rows(laundered)

    def observable(path: Path) -> tuple[Any, ...]:
        indexes = _rows(
            path,
            "SELECT name, sql FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name IN ('subjective_feelings', 'subjective_feeling_idempotency') "
            "ORDER BY name",
        )
        return (
            _version(path),
            _ddl(path),
            _feelings(path),
            _ledger(path),
            _sequence(path),
            indexes,
        )

    assert observable(pristine) == observable(laundered)
    for path in (pristine, laundered):
        assert "AUTOINCREMENT" in _ddl(path)
        async with open_database(path) as db:
            await run_migrations(db)


@pytest.mark.parametrize(
    ("transform", "message"),
    [
        (
            lambda sql: sql.replace(
                "note            TEXT,",
                "note            TEXT CHECK(length(note) < 500),",
            ),
            "unrecognized",
        ),
        (
            lambda sql: sql.replace("length(trim(note)) > 0", "length(trim(note)) > 1"),
            "unrecognized",
        ),
        (
            lambda sql: re.sub(
                r"\s*id\s+INTEGER PRIMARY KEY\s*,",
                " id TEXT PRIMARY KEY ,",
                sql,
                count=1,
            ),
            "unrecognized",
        ),
    ],
)
@pytest.mark.asyncio
async def test_unrecognized_table_definition_fails_closed(
    db_path: Path,
    transform: Any,
    message: str,
) -> None:
    await _make_v14_feelings(db_path, feeling_id=1)
    await _rebuild_feelings(db_path, _drift_ddl(transform))
    before_ddl = _ddl(db_path)

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match=message):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _ddl(db_path) == before_ddl
    assert len(_feelings(db_path)) == 1


@pytest.mark.asyncio
async def test_unexpected_index_fails_closed(db_path: Path) -> None:
    await _make_v14_feelings(db_path)
    await _drift_feelings(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("CREATE INDEX idx_feelings_extra ON subjective_feelings(note)")
        await db.commit()
    before_indexes = _rows(
        db_path,
        "SELECT name FROM sqlite_master WHERE type = 'index' "
        "AND tbl_name = 'subjective_feelings' ORDER BY name",
    )

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="indexes do not match"):
            await run_migrations(db)

    assert (
        _rows(
            db_path,
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name = 'subjective_feelings' ORDER BY name",
        )
        == before_indexes
    )


@pytest.mark.asyncio
async def test_trigger_referencing_feelings_fails_closed(db_path: Path) -> None:
    await _make_v14_feelings(db_path)
    await _drift_feelings(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "CREATE TRIGGER feeling_insert AFTER INSERT ON subjective_feelings BEGIN SELECT 1; END"
        )
        await db.commit()
    before_ddl = _ddl(db_path)

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="trigger"):
            await run_migrations(db)

    assert _ddl(db_path) == before_ddl
    assert _version(db_path) == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_inbound_foreign_key_fails_closed(db_path: Path) -> None:
    await _make_v14_feelings(db_path)
    await _drift_feelings(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "CREATE TABLE feeling_child (id INTEGER PRIMARY KEY, feeling_id INTEGER "
            "REFERENCES subjective_feelings(id) ON DELETE CASCADE)"
        )
        await db.commit()
    before_ddl = _ddl(db_path)

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="foreign key"):
            await run_migrations(db)

    assert _ddl(db_path) == before_ddl
    assert _version(db_path) == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_missing_ledger_index_fails_closed(db_path: Path) -> None:
    await _make_v14_feelings(db_path)
    await _drift_feelings(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("DROP INDEX idx_feeling_idempotency_feeling")
        await db.commit()

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="indexes do not match"):
            await run_migrations(db)

    assert "AUTOINCREMENT" not in _ddl(db_path)
    assert _version(db_path) == SCHEMA_VERSION


@pytest.mark.parametrize(
    ("view_sql", "view_name"),
    [
        (
            "CREATE VIEW feeling_view AS SELECT id, energy FROM subjective_feelings",
            "feeling_view",
        ),
        (
            (
                "CREATE VIEW feeling_ledger_view AS SELECT idempotency_key "
                "FROM subjective_feeling_idempotency"
            ),
            "feeling_ledger_view",
        ),
    ],
    ids=["feelings-view", "ledger-view"],
)
@pytest.mark.asyncio
async def test_related_view_fails_closed_before_rebuild(
    db_path: Path,
    view_sql: str,
    view_name: str,
) -> None:
    await _make_v14_feelings(db_path, feeling_id=2, with_ledger=False)
    await _drift_feelings(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute(view_sql)
        await db.commit()
    before_ddl = _ddl(db_path)
    before_view = _rows(
        db_path,
        "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = ?",
        (view_name,),
    )

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="view"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _ddl(db_path) == before_ddl
    assert (
        _rows(
            db_path,
            "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = ?",
            (view_name,),
        )
        == before_view
    )
    assert len(_feelings(db_path)) == 1
    _assert_integrity(db_path)


@pytest.mark.asyncio
async def test_failed_repair_rolls_back_every_change(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _make_v14_feelings(db_path, feeling_id=4, with_ledger=False)
    await _drift_feelings(db_path)
    before_ddl = _ddl(db_path)
    before_feelings = _feelings(db_path)
    before_ledger = _ledger(db_path)

    original_validate = subjective_feelings_schema.validate_subjective_feelings_shape
    calls = 0

    async def failing_validate(db: aiosqlite.Connection) -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise SchemaRepairError("forced post-rebuild failure")
        await original_validate(db)

    monkeypatch.setattr(
        subjective_feelings_schema,
        "validate_subjective_feelings_shape",
        failing_validate,
    )

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="forced post-rebuild failure"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _ddl(db_path) == before_ddl
    assert _feelings(db_path) == before_feelings
    assert _ledger(db_path) == before_ledger
    assert (
        _rows(
            db_path,
            "SELECT name FROM sqlite_master WHERE name = 'subjective_feelings_rebuilt'",
        )
        == []
    )
    _assert_integrity(db_path)


@pytest.mark.asyncio
async def test_concurrent_starters_repair_once_and_both_validate(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _make_v14_feelings(db_path, feeling_id=2, with_ledger=False)
    await _drift_feelings(db_path)

    blocked = asyncio.Event()
    release = asyncio.Event()
    repair_calls = 0
    original_repair = subjective_feelings_schema.repair_subjective_feelings_shape

    async def paused_repair(db: aiosqlite.Connection) -> None:
        nonlocal repair_calls
        repair_calls += 1
        blocked.set()
        await release.wait()
        await original_repair(db)

    monkeypatch.setattr(
        subjective_feelings_schema,
        "repair_subjective_feelings_shape",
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
    assert "AUTOINCREMENT" in _ddl(db_path)
    assert _sequence(db_path) == 2
    _assert_integrity(db_path)


@pytest.mark.asyncio
async def test_canonical_sequence_deficit_with_existing_binding_fails_closed(
    db_path: Path,
) -> None:
    await _make_v14_feelings(db_path, feeling_id=2)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE sqlite_sequence SET seq = 0 WHERE name = 'subjective_feelings'")
        await db.commit()
    before_ddl = _ddl(db_path)
    before_feelings = _feelings(db_path)
    before_ledger = _ledger(db_path)

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="no immutable evidence"):
            await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _ddl(db_path) == before_ddl
    assert _feelings(db_path) == before_feelings
    assert _ledger(db_path) == before_ledger
    assert _sequence(db_path) == 0
    _assert_integrity(db_path)


@pytest.mark.asyncio
async def test_canonical_sequence_deficit_with_only_deleted_ledger_is_reseeded(
    db_path: Path,
) -> None:
    await _make_v14_feelings(db_path, feeling_id=3)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("DELETE FROM subjective_feelings WHERE id = 3")
        await db.execute("UPDATE sqlite_sequence SET seq = 0 WHERE name = 'subjective_feelings'")
        await db.commit()
    before_ddl = _ddl(db_path)

    async with open_database(db_path) as db:
        await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _ddl(db_path) == before_ddl
    assert "AUTOINCREMENT" in _ddl(db_path)
    assert _feelings(db_path) == []
    assert len(_ledger(db_path)) == 1
    assert _sequence(db_path) == 3
    _assert_integrity(db_path)

    async with open_database(db_path) as db:
        repository = SQLiteRepository(db)
        replacement = await repository.save_feeling(
            SubjectiveFeeling(timestamp=datetime.fromisoformat(_CREATED_AT), energy=2)
        )
        assert replacement.id is not None and replacement.id > 3
        with pytest.raises(ConflictError, match="deleted"):
            await repository.save_feeling(
                SubjectiveFeeling(timestamp=datetime.fromisoformat(_CREATED_AT), energy=4),
                idempotency_key="key-1",
                request_fingerprint="fingerprint-1",
            )


@pytest.mark.asyncio
async def test_v13_canonical_feelings_upgrade_preserves_rows(db_path: Path) -> None:
    await _make_v13_feelings(db_path)
    before_feelings = _feelings(db_path)
    before_ledger = _ledger(db_path)

    async with open_database(db_path) as db:
        await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert _feelings(db_path) == before_feelings
    assert _ledger(db_path) == before_ledger
    race_columns = {str(row["name"]) for row in _rows(db_path, "PRAGMA table_info(race_results)")}
    assert "invalidated_at" in race_columns
    _assert_integrity(db_path)


@pytest.mark.asyncio
async def test_v13_safe_drift_is_repaired_inside_v14_transaction(db_path: Path) -> None:
    await _make_v13_feelings(db_path)
    async with aiosqlite.connect(db_path) as db:
        # No retained key resolves to a live row, so the recognized legacy
        # schema is safe to rebuild.
        await db.execute("DELETE FROM subjective_feeling_idempotency")
        await db.commit()
    before_feelings = _feelings(db_path)
    await _drift_feelings(db_path)
    assert "AUTOINCREMENT" not in _ddl(db_path)

    async with open_database(db_path) as db:
        await run_migrations(db)

    assert _version(db_path) == SCHEMA_VERSION
    assert "AUTOINCREMENT" in _ddl(db_path)
    assert _feelings(db_path) == before_feelings
    assert _ledger(db_path) == []
    assert _sequence(db_path) == 5
    race_columns = {str(row["name"]) for row in _rows(db_path, "PRAGMA table_info(race_results)")}
    assert "invalidated_at" in race_columns
    _assert_integrity(db_path)


@pytest.mark.asyncio
async def test_v13_ambiguous_drift_rolls_back_v14_transaction(db_path: Path) -> None:
    await _make_v13_feelings(db_path)
    await _drift_feelings(db_path)
    before_ddl = _ddl(db_path)
    before_feelings = _feelings(db_path)
    before_ledger = _ledger(db_path)
    race_columns_before = {
        str(row["name"]) for row in _rows(db_path, "PRAGMA table_info(race_results)")
    }

    async with open_database(db_path) as db:
        with pytest.raises(SchemaRepairError, match="no immutable evidence"):
            await run_migrations(db)

    assert _version(db_path) == 13
    assert _ddl(db_path) == before_ddl
    assert _feelings(db_path) == before_feelings
    assert _ledger(db_path) == before_ledger
    assert {
        str(row["name"]) for row in _rows(db_path, "PRAGMA table_info(race_results)")
    } == race_columns_before
    assert (
        _rows(
            db_path,
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'race_result_idempotency'",
        )
        == []
    )
    _assert_integrity(db_path)
