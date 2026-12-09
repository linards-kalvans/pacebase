"""Fail-closed validation and narrow repair for subjective feelings.

The canonical v6 table declares ``id INTEGER PRIMARY KEY AUTOINCREMENT``. Some
databases advertise the current schema version while carrying the same table
without ``AUTOINCREMENT``. In that shape SQLite reuses the highest rowid after a
hard delete, and the idempotency ledger intentionally survives deletes by
numeric ``feeling_id``. A delayed replay can then resolve its key to an
unrelated replacement row instead of reporting the original feeling as deleted,
which silently returns the wrong data.

Startup therefore validates the exact canonical (or the single recognized
legacy) table definition, the ledger shape and its bindings, and the allocation
sequence. The only repair is a rebuild of the recognized legacy table into the
canonical definition, followed by seeding ``sqlite_sequence`` beyond every
retained row and ledger id. No ledger entry is created, moved or rewritten.

Unknown table definitions, unexpected indexes, foreign keys and triggers are
refused: a rebuild could otherwise drop a constraint or discard trigger
semantics.

Repair is allowed only when the ledger has no entry that still resolves to an
existing feeling. A retained binding to an existing row cannot be proven
original: the drifted allocation history may already have reused that id, and a
matching ``created_at`` is not immutable evidence because a replacement can be
written with the same timestamp. With no trustworthy proof source in the schema,
startup refuses instead of guessing. Retained ledger entries whose feeling is
gone are kept and simply bound the sequence; they are not blanket-rejected.

No durable provenance separates a pristine canonical database from one that was
externally rebuilt after a reuse and re-seeded to look canonical. A canonical
table with an adequate sequence is therefore accepted as-is: rejecting every
live binding would reject every legitimate keyed feeling on the next restart,
which would break normal operation. This guard refuses to repair over ambiguity;
it cannot certify historical bindings that are already observationally
identical to correct ones.

Deleted ledger ids are bounded by ``MAX(feeling_id)`` of the retained ledger and
are seeded past by repair. Deleted ids that were never ledgered are not
provably bounded by any stored state, but no retained ledger entry can refer to
them, so allocating such an id again cannot misbind a surviving key. They are
not invented or resurrected here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import aiosqlite

from pacebase.adapters.sqlite.schema_inspection import (
    column_map,
    column_rows,
    identifier_key,
    index_columns,
    index_rows,
    index_sql,
    normalized_sql,
    table_sql,
)
from pacebase.adapters.sqlite.schema_v6 import V6_SCHEMA_STATEMENTS
from pacebase.domain.errors import SchemaRepairError

TABLE = "subjective_feelings"
LEDGER = "subjective_feeling_idempotency"
_REBUILT_TABLE = "subjective_feelings_rebuilt"
_INDEX = "idx_feelings_timestamp"
_LEDGER_INDEX = "idx_feeling_idempotency_feeling"


@dataclass(frozen=True)
class _Column:
    name: str
    type: str
    not_null: bool
    default: str | None
    primary_key: bool


_COLUMNS: tuple[_Column, ...] = (
    _Column("id", "INTEGER", False, None, True),
    _Column("timestamp", "TEXT", True, None, False),
    _Column("energy", "INTEGER", False, None, False),
    _Column("sleep_quality", "INTEGER", False, None, False),
    _Column("soreness", "INTEGER", False, None, False),
    _Column("stress", "INTEGER", False, None, False),
    _Column("motivation", "INTEGER", False, None, False),
    _Column("note", "TEXT", False, None, False),
    _Column("created_at", "TEXT", True, None, False),
    _Column("updated_at", "TEXT", True, None, False),
)

_LEDGER_COLUMNS: tuple[_Column, ...] = (
    _Column("idempotency_key", "TEXT", True, None, True),
    _Column("request_fingerprint", "TEXT", True, None, False),
    _Column("feeling_id", "INTEGER", True, None, False),
    _Column("created_at", "TEXT", True, None, False),
)

_CANONICAL_CREATE = next(
    statement
    for statement in V6_SCHEMA_STATEMENTS
    if "CREATE TABLE subjective_feelings_new" in statement
)
_CANONICAL_BODY = _CANONICAL_CREATE.replace(
    "CREATE TABLE subjective_feelings_new", "CREATE TABLE subjective_feelings", 1
)
# Built from the migration statement itself so the accepted canonical shape can
# never drift from the one the v6 migration writes.
_CANONICAL_DDL = normalized_sql(_CANONICAL_BODY).replace('"', "")
_LEGACY_DDL = normalized_sql(_CANONICAL_BODY.replace("AUTOINCREMENT", "")).replace('"', "")
_CANONICAL_INDEX_SQL = normalized_sql(
    next(
        statement
        for statement in V6_SCHEMA_STATEMENTS
        if "CREATE INDEX idx_feelings_timestamp" in statement
    )
).replace('"', "")
_LEDGER_CREATE = next(
    statement
    for statement in V6_SCHEMA_STATEMENTS
    if "CREATE TABLE subjective_feeling_idempotency" in statement
)
_LEDGER_DDL = normalized_sql(_LEDGER_CREATE).replace('"', "")
_LEDGER_INDEX_SQL = normalized_sql(
    next(
        statement
        for statement in V6_SCHEMA_STATEMENTS
        if "CREATE INDEX idx_feeling_idempotency_feeling" in statement
    )
).replace('"', "")

_RELATED_IDENTIFIER = re.compile(
    rf"\b({TABLE}|{LEDGER})\b",
    re.IGNORECASE,
)


async def _table_ddl(db: aiosqlite.Connection) -> str:
    ddl = await table_sql(db, TABLE)
    if ddl is None:
        raise SchemaRepairError(
            "subjective_feelings table is missing; cannot verify feeling identity"
        )
    return ddl


def _ddl_key(ddl: str) -> str:
    return normalized_sql(ddl).replace('"', "")


def _validate_column(spec: _Column, row: tuple[object, ...]) -> None:
    actual_name = str(row[1])
    actual_type = str(row[2]).strip().upper()
    actual_not_null = bool(int(str(row[3])))
    actual_default = None if row[4] is None else str(row[4]).strip()
    actual_primary_key = bool(int(str(row[5])))
    if (
        actual_type != spec.type
        or actual_not_null != spec.not_null
        or actual_default != spec.default
        or actual_primary_key != spec.primary_key
    ):
        raise SchemaRepairError(
            f"{TABLE} column {actual_name!r} has unexpected metadata "
            f"(type={actual_type!r}, not_null={actual_not_null}, "
            f"default={actual_default!r}, primary_key={actual_primary_key}); "
            f"expected {spec.name} ({spec.type}, not_null={spec.not_null}, "
            f"default={spec.default!r}, primary_key={spec.primary_key})"
        )


async def _validate_columns(
    db: aiosqlite.Connection, table: str, specs: tuple[_Column, ...]
) -> None:
    rows = await column_rows(db, table)
    columns = column_map(rows)
    expected = {spec.name for spec in specs}
    unexpected = sorted(str(row[1]) for key, row in columns.items() if key not in expected)
    if unexpected:
        raise SchemaRepairError(f"{table} has unexpected columns: " + ", ".join(unexpected))
    for spec in specs:
        row = columns.get(spec.name)
        if row is None:
            raise SchemaRepairError(f"{table} is missing required column {spec.name}")
        _validate_column(spec, row)


async def _validate_named_indexes(
    db: aiosqlite.Connection,
    *,
    table: str,
    expected: dict[str, tuple[tuple[str, bool], ...]],
    expected_sql: dict[str, str],
    allow_autoindex: bool,
) -> None:
    named: dict[str, tuple[object, ...]] = {}
    autoindexes = 0
    for row in await index_rows(db, table):
        index_name = str(row[1])
        origin = str(row[3])
        if origin == "c":
            named[identifier_key(index_name)] = row
        elif origin == "pk" and allow_autoindex:
            autoindexes += 1
        else:
            raise SchemaRepairError(f"{table} has unexpected index {index_name!r}")

    if set(named) != set(expected):
        raise SchemaRepairError(f"{table} indexes do not match the canonical shape")
    if allow_autoindex and autoindexes != 1:
        raise SchemaRepairError(f"{table} primary-key index is missing or duplicated")

    for index_name, expected_columns in expected.items():
        row = named[index_name]
        actual_name = str(row[1])
        if bool(int(str(row[2]))) or bool(int(str(row[4]))):
            raise SchemaRepairError(
                f"{table} index {index_name!r} has unexpected uniqueness or partiality"
            )
        if await index_columns(db, actual_name) != expected_columns:
            raise SchemaRepairError(f"{table} index {index_name!r} has unexpected columns")
        actual_sql = await index_sql(db, actual_name)
        if (
            actual_sql is None
            or normalized_sql(actual_sql).replace('"', "") != expected_sql[index_name]
        ):
            raise SchemaRepairError(f"{table} index {index_name!r} has an unexpected definition")


async def _validate_feeling_indexes(db: aiosqlite.Connection) -> None:
    await _validate_named_indexes(
        db,
        table=TABLE,
        expected={_INDEX: (("timestamp", False),)},
        expected_sql={_INDEX: _CANONICAL_INDEX_SQL},
        allow_autoindex=False,
    )


async def _validate_ledger_indexes(db: aiosqlite.Connection) -> None:
    await _validate_named_indexes(
        db,
        table=LEDGER,
        expected={_LEDGER_INDEX: (("feeling_id", False),)},
        expected_sql={_LEDGER_INDEX: _LEDGER_INDEX_SQL},
        allow_autoindex=True,
    )


async def _validate_no_foreign_keys(db: aiosqlite.Connection) -> None:
    for table in (TABLE, LEDGER):
        cursor = await db.execute(f"PRAGMA foreign_key_list({table})")
        if await cursor.fetchall():
            raise SchemaRepairError(
                f"{table} has unexpected foreign keys; refusing to accept or rebuild it"
            )


async def _validate_no_inbound_references(db: aiosqlite.Connection) -> None:
    cursor = await db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    for (name,) in await cursor.fetchall():
        child = str(name)
        if identifier_key(child) in (TABLE, LEDGER):
            continue
        escaped = child.replace('"', '""')
        fk_cursor = await db.execute(f'PRAGMA foreign_key_list("{escaped}")')
        for row in await fk_cursor.fetchall():
            parent = identifier_key(str(row[2]))
            if parent in (TABLE, LEDGER):
                raise SchemaRepairError(
                    f"{child} references {parent} with a foreign key; refusing to "
                    "rebuild a table that child rows depend on"
                )

    trigger_cursor = await db.execute(
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'trigger'"
    )
    for name, tbl_name, sql in await trigger_cursor.fetchall():
        if identifier_key(str(tbl_name)) in (TABLE, LEDGER) or _RELATED_IDENTIFIER.search(
            str(sql or "")
        ):
            raise SchemaRepairError(
                f"trigger {str(name)!r} references feeling state; refusing to "
                "rebuild without preserving trigger semantics"
            )


async def _validate_no_related_views(db: aiosqlite.Connection) -> None:
    """Refuse a rebuild while a view depends on feeling state.

    ``ALTER TABLE ... RENAME`` can rewrite dependent view definitions, so a
    rebuild must not run under an unknown view contract. This check runs only on
    the rebuild path; a healthy canonical table may still be read through views.
    """
    cursor = await db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'view'")
    for name, sql in await cursor.fetchall():
        if _RELATED_IDENTIFIER.search(str(sql or "")):
            raise SchemaRepairError(
                f"view {str(name)!r} depends on subjective feeling state; refusing "
                "to rebuild the table under an unknown view contract. Drop or "
                "migrate the view, then retry startup."
            )


async def _validate_ledger_shape(db: aiosqlite.Connection) -> None:
    ddl = await table_sql(db, LEDGER)
    if ddl is None:
        raise SchemaRepairError(
            "subjective_feeling_idempotency table is missing; cannot verify feeling retry identity"
        )
    await _validate_columns(db, LEDGER, _LEDGER_COLUMNS)
    await _validate_ledger_indexes(db)
    await _validate_no_foreign_keys(db)
    if _ddl_key(ddl) != _LEDGER_DDL:
        raise SchemaRepairError(
            "subjective_feeling_idempotency has an unrecognized definition; "
            "refusing to trust its bindings"
        )


async def _validate_ledger_bindings(db: aiosqlite.Connection) -> None:
    cursor = await db.execute(
        "SELECT l.idempotency_key, l.feeling_id, l.created_at, f.created_at "
        f"FROM {LEDGER} l JOIN {TABLE} f ON f.id = l.feeling_id "
        "WHERE f.created_at != l.created_at LIMIT 1"
    )
    row = await cursor.fetchone()
    if row is not None:
        raise SchemaRepairError(
            "idempotency ledger entry "
            f"{str(row[0])!r} points at feeling id={int(row[1])} whose creation "
            f"time ({str(row[3])!r}) differs from the recorded binding "
            f"({str(row[2])!r}); the id may have been reused. Restore the original "
            "feeling from a trusted backup or audit the affected keys; startup "
            "will not guess which row the key created."
        )

    cursor = await db.execute(
        f"SELECT idempotency_key, feeling_id FROM {LEDGER} WHERE feeling_id < 1 LIMIT 1"
    )
    row = await cursor.fetchone()
    if row is not None:
        raise SchemaRepairError(
            f"idempotency ledger entry {str(row[0])!r} has invalid feeling_id "
            f"{int(row[1])}; refusing to trust it"
        )


async def _require_no_existing_ledger_bindings(db: aiosqlite.Connection) -> None:
    """Refuse repair while any key still resolves to a retained row.

    An id could already have been reused during the unsafe allocation history,
    and neither the retained id nor ``created_at`` is immutable evidence of the
    original binding. A matching timestamp does not make the binding provable.
    """
    cursor = await db.execute(
        "SELECT l.idempotency_key, l.feeling_id "
        f"FROM {LEDGER} l JOIN {TABLE} f ON f.id = l.feeling_id "
        "ORDER BY l.idempotency_key LIMIT 1"
    )
    row = await cursor.fetchone()
    if row is not None:
        raise SchemaRepairError(
            "idempotency ledger entry "
            f"{str(row[0])!r} still resolves to feeling id={int(row[1])}. The "
            "table's allocation history is unsafe (ids may have been reused) and "
            "no immutable evidence proves the binding is the original; a matching "
            "creation time is not proof. Restore from a trusted backup or audit "
            "and clear the affected keys; startup will not rebuild over this "
            "ambiguity."
        )


async def _allocation_bounds(db: aiosqlite.Connection) -> tuple[int, int, int]:
    cursor = await db.execute(f"SELECT COALESCE(MAX(id), 0) FROM {TABLE}")
    row = await cursor.fetchone()
    max_row = int(row[0]) if row is not None else 0
    cursor = await db.execute(f"SELECT COALESCE(MAX(feeling_id), 0) FROM {LEDGER}")
    row = await cursor.fetchone()
    max_ledger = int(row[0]) if row is not None else 0
    return max_row, max_ledger, await _sequence_value(db)


async def _sequence_value(db: aiosqlite.Connection) -> int:
    cursor = await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
    )
    if await cursor.fetchone() is None:
        return 0
    cursor = await db.execute("SELECT name, seq FROM sqlite_sequence")
    for name, seq in await cursor.fetchall():
        if identifier_key(str(name)) == identifier_key(TABLE):
            return int(seq)
    return 0


async def _stored_table_name(db: aiosqlite.Connection) -> str:
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND lower(name) = lower(?)",
        (TABLE,),
    )
    row = await cursor.fetchone()
    return str(row[0]) if row is not None else TABLE


async def _set_sequence(db: aiosqlite.Connection, value: int) -> None:
    stored_table = await _stored_table_name(db)
    cursor = await db.execute("SELECT name FROM sqlite_sequence")
    for (name,) in await cursor.fetchall():
        if identifier_key(str(name)) == identifier_key(TABLE):
            await db.execute("DELETE FROM sqlite_sequence WHERE name = ?", (name,))
    await db.execute(
        "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
        (stored_table, max(value, 0)),
    )


async def validate_subjective_feelings_shape(db: aiosqlite.Connection) -> None:
    """Validate the canonical feeling table, ledger and allocation sequence.

    Read-only. A missing ``AUTOINCREMENT`` is reported separately from unknown
    definitions so startup can repair only the recognized legacy shape.
    """
    ddl = await _table_ddl(db)
    ddl_key = _ddl_key(ddl)
    if ddl_key == _LEGACY_DDL:
        raise SchemaRepairError(
            "subjective_feelings id column lacks PRIMARY KEY AUTOINCREMENT; "
            "deleted ids can be reused and misbind retained idempotency keys"
        )
    if ddl_key != _CANONICAL_DDL:
        raise SchemaRepairError(
            "subjective_feelings table definition is not the recognized canonical "
            "or AUTOINCREMENT-less v6 shape; refusing to serve an unknown schema"
        )

    await _validate_columns(db, TABLE, _COLUMNS)
    await _validate_feeling_indexes(db)
    await _validate_no_foreign_keys(db)
    await _validate_no_inbound_references(db)
    await _validate_ledger_shape(db)
    await _validate_ledger_bindings(db)

    max_row, max_ledger, sequence = await _allocation_bounds(db)
    required = max(max_row, max_ledger)
    if sequence < required:
        raise SchemaRepairError(
            f"subjective_feelings allocation state is unsafe: sqlite_sequence="
            f"{sequence} does not exceed stored id {required}; a new feeling could "
            "reuse an id referenced by the idempotency ledger"
        )


async def _rebuild_canonical(db: aiosqlite.Connection) -> None:
    if await table_sql(db, _REBUILT_TABLE) is not None:
        raise SchemaRepairError(
            f"{_REBUILT_TABLE} already exists; refusing to overwrite an unknown object"
        )
    rebuilt_sql = _CANONICAL_BODY.replace(
        "CREATE TABLE subjective_feelings",
        f"CREATE TABLE {_REBUILT_TABLE}",
        1,
    )
    await db.execute(rebuilt_sql)
    columns = ", ".join(spec.name for spec in _COLUMNS)
    await db.execute(f"INSERT INTO {_REBUILT_TABLE} ({columns}) SELECT {columns} FROM {TABLE}")
    await db.execute(f"DROP TABLE {TABLE}")
    await db.execute(f"ALTER TABLE {_REBUILT_TABLE} RENAME TO {TABLE}")
    await db.execute(f"CREATE INDEX {_INDEX} ON {TABLE}(timestamp)")


async def repair_subjective_feelings_shape(db: aiosqlite.Connection) -> None:
    """Rebuild the recognized AUTOINCREMENT-less table and seed allocation.

    The caller must own a write transaction. Validation runs again after the
    rebuild; any failure propagates so the caller rolls back every statement.
    """
    ddl = await _table_ddl(db)
    ddl_key = _ddl_key(ddl)
    if ddl_key not in (_CANONICAL_DDL, _LEGACY_DDL):
        raise SchemaRepairError(
            "subjective_feelings has an unrecognized definition; refusing to rebuild it"
        )

    await _validate_columns(db, TABLE, _COLUMNS)
    await _validate_feeling_indexes(db)
    await _validate_no_foreign_keys(db)
    await _validate_no_inbound_references(db)
    if ddl_key == _LEGACY_DDL:
        await _validate_no_related_views(db)
    await _validate_ledger_shape(db)
    await _validate_ledger_bindings(db)

    max_row, max_ledger, sequence = await _allocation_bounds(db)
    required = max(max_row, max_ledger)
    unsafe_allocation = ddl_key == _LEGACY_DDL or sequence < required
    if unsafe_allocation:
        await _require_no_existing_ledger_bindings(db)
    if ddl_key == _LEGACY_DDL:
        await _rebuild_canonical(db)
    if unsafe_allocation:
        await _set_sequence(db, required)

    await validate_subjective_feelings_shape(db)


async def ensure_subjective_feelings_shape(db: aiosqlite.Connection) -> None:
    """Validate and, when recognized safe, repair inside the caller's transaction.

    Used by the v14 migration step so a safe rebuild commits atomically with the
    version bump, while any ambiguity raises and rolls the whole step back.
    """
    try:
        await validate_subjective_feelings_shape(db)
    except SchemaRepairError:
        await repair_subjective_feelings_shape(db)
