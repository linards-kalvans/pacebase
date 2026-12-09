"""Validation and narrow repair for the auditable plan revision log.

The canonical shape lives in :mod:`pacebase.adapters.sqlite.schema_v8`. A
database that advertises ``user_version = 14`` is not automatically trusted:
startup validates that ``plan_revisions`` still has every required column,
constraint, foreign key and index. Missing legacy columns are repaired only when
the canonical definition can fill existing rows without inventing audit history.

``warnings_json`` may be added with its canonical ``[]`` default only when the
revision table is empty. A populated table cannot prove that historical
revisions had no warnings, so that case fails closed instead of inventing empty
warning history. ``actor``, ``source`` and ``request_fingerprint`` are nullable,
so adding them leaves existing values unknown rather than fabricated. A missing
``request_fingerprint`` is only safe when no stored revision uses an idempotency
key; a keyed revision with a NULL fingerprint is rejected even when the column
exists, because its retries cannot be verified. Missing revision numbers,
versions, reasons, timestamps, snapshots, diffs or idempotency keys are
ambiguous and fail loudly. Repairs are executed by ``database.run_migrations``
inside its ``BEGIN IMMEDIATE`` transaction, so a failed validation rolls back
every DDL statement.
"""

from __future__ import annotations

from dataclasses import dataclass

import aiosqlite

from pacebase.adapters.sqlite.schema_inspection import (
    column_map,
    column_rows,
    identifier_key,
    index_columns,
    index_rows,
    normalized_sql,
    table_sql,
)
from pacebase.domain.errors import SchemaRepairError

TABLE = "plan_revisions"


@dataclass(frozen=True)
class _Column:
    name: str
    type: str
    not_null: bool
    default: str | None
    primary_key: bool


# Canonical column order and metadata from schema_v8. Order is used only for
# safe repair; validation compares columns by SQLite identifier key so a repair
# that appends a missing column is accepted.
_COLUMNS: tuple[_Column, ...] = (
    _Column("id", "INTEGER", False, None, True),
    _Column("plan_id", "INTEGER", True, None, False),
    _Column("revision", "INTEGER", True, None, False),
    _Column("base_version", "INTEGER", True, None, False),
    _Column("version", "INTEGER", True, None, False),
    _Column("reason", "TEXT", True, None, False),
    _Column("actor", "TEXT", False, None, False),
    _Column("source", "TEXT", False, None, False),
    _Column("created_at", "TEXT", True, None, False),
    _Column("idempotency_key", "TEXT", False, None, False),
    _Column("request_fingerprint", "TEXT", False, None, False),
    _Column("snapshot_json", "TEXT", True, None, False),
    _Column("diff_json", "TEXT", True, None, False),
    _Column("warnings_json", "TEXT", True, "'[]'", False),
)

_REQUIRED_COLUMNS = {column.name for column in _COLUMNS}

# Only these missing columns can be added without guessing stored audit data.
# warnings_json is further restricted to an empty revision table by repair.
_SAFE_REPAIR_COLUMNS: dict[str, str] = {
    "actor": "TEXT",
    "source": "TEXT",
    "request_fingerprint": "TEXT",
    "warnings_json": "TEXT NOT NULL DEFAULT '[]'",
}

_REQUIRED_CHECKS: tuple[str, ...] = (
    "CHECK(REVISION>0)",
    "CHECK(BASE_VERSION>=0)",
    "CHECK(VERSION>=0)",
    "CHECK(VERSION>=BASE_VERSION)",
)

_REQUIRED_UNIQUE_TABLE_CONSTRAINTS: tuple[str, ...] = (
    "UNIQUE(PLAN_ID,REVISION)",
    "UNIQUE(PLAN_ID,IDEMPOTENCY_KEY)",
)

_REQUIRED_UNIQUE_INDEXES: tuple[tuple[str, ...], ...] = (
    ("plan_id", "revision"),
    ("plan_id", "idempotency_key"),
)

_REQUIRED_NAMED_INDEXES: dict[str, tuple[tuple[str, bool], ...]] = {
    "idx_plan_revisions_plan": (("plan_id", False), ("revision", True)),
    "idx_plan_revisions_created": (("plan_id", False), ("created_at", False)),
}


async def _table_sql(db: aiosqlite.Connection) -> str | None:
    return await table_sql(db, TABLE)


def _validate_column(spec: _Column, row: tuple[object, ...]) -> None:
    actual_name = str(row[1])
    actual_type = str(row[2]).strip().upper()
    actual_not_null = bool(int(str(row[3])))
    actual_default = None if row[4] is None else str(row[4]).strip()
    actual_primary_key = bool(int(str(row[5])))
    found = (
        f"type={actual_type!r}, not_null={actual_not_null}, "
        f"default={actual_default!r}, primary_key={actual_primary_key}"
    )
    expected = (
        f"type={spec.type!r}, not_null={spec.not_null}, "
        f"default={spec.default!r}, primary_key={spec.primary_key}"
    )
    if (
        actual_type != spec.type
        or actual_not_null != spec.not_null
        or actual_default != spec.default
        or actual_primary_key != spec.primary_key
    ):
        raise SchemaRepairError(
            f"plan_revisions column {actual_name!r} has unexpected metadata "
            f"({found}); expected {spec.name} ({expected})"
        )


def _validate_table_constraints(table_sql: str) -> None:
    normalized = normalized_sql(table_sql)
    for fragment in _REQUIRED_CHECKS:
        if fragment not in normalized:
            raise SchemaRepairError(
                f"plan_revisions table definition is missing required CHECK constraint {fragment}"
            )
    for fragment in _REQUIRED_UNIQUE_TABLE_CONSTRAINTS:
        if fragment not in normalized:
            raise SchemaRepairError(
                f"plan_revisions table definition is missing required UNIQUE constraint {fragment}"
            )


async def _validate_foreign_keys(db: aiosqlite.Connection) -> None:
    cursor = await db.execute(f"PRAGMA foreign_key_list({TABLE})")
    rows = [tuple(row) for row in await cursor.fetchall()]
    matches = [
        row
        for row in rows
        if identifier_key(str(row[2])) == "plans"
        and identifier_key(str(row[3])) == "plan_id"
        and identifier_key(str(row[4])) == "id"
        and str(row[6]).upper() == "CASCADE"
    ]
    if len(rows) != 1 or len(matches) != 1:
        raise SchemaRepairError(
            "plan_revisions foreign keys do not match the required "
            "plan_id REFERENCES plans(id) ON DELETE CASCADE reference"
        )


async def _validate_indexes(db: aiosqlite.Connection) -> None:
    indexes = await index_rows(db, TABLE)

    unique_indexes: set[tuple[str, ...]] = set()
    named_indexes: dict[str, tuple[object, ...]] = {}
    for row in indexes:
        index_name = str(row[1])
        unique = bool(int(str(row[2])))
        origin = str(row[3])
        partial = bool(int(str(row[4])))
        if partial:
            raise SchemaRepairError(f"plan_revisions has unexpected partial index {index_name!r}")
        if unique:
            columns = await index_columns(db, index_name)
            unique_indexes.add(tuple(name for name, _ in columns))
        if origin == "c":
            named_indexes[identifier_key(index_name)] = row

    required_unique = set(_REQUIRED_UNIQUE_INDEXES)
    if unique_indexes != required_unique:
        raise SchemaRepairError(
            "plan_revisions uniqueness does not match the required "
            "(plan_id, revision) and (plan_id, idempotency_key) constraints"
        )

    for expected_name, expected_columns in _REQUIRED_NAMED_INDEXES.items():
        named_row = named_indexes.get(expected_name)
        if named_row is None:
            raise SchemaRepairError(f"plan_revisions is missing required index {expected_name!r}")
        actual_name = str(named_row[1])
        if bool(int(str(named_row[2]))) or bool(int(str(named_row[4]))):
            raise SchemaRepairError(
                f"plan_revisions index {expected_name!r} has unexpected uniqueness or partiality"
            )
        actual_columns = await index_columns(db, actual_name)
        if actual_columns != expected_columns:
            raise SchemaRepairError(
                f"plan_revisions index {expected_name!r} has columns {actual_columns!r}; "
                f"expected {expected_columns!r}"
            )


async def _validate_rows(db: aiosqlite.Connection) -> None:
    cursor = await db.execute(f"PRAGMA foreign_key_check({TABLE})")
    if await cursor.fetchall():
        raise SchemaRepairError(
            "plan_revisions contains revisions whose plan no longer exists; "
            "refusing to serve unsafe audit history"
        )


async def _validate_idempotency_fingerprints(db: aiosqlite.Connection) -> None:
    cursor = await db.execute(
        "SELECT 1 FROM plan_revisions "
        "WHERE idempotency_key IS NOT NULL AND request_fingerprint IS NULL LIMIT 1"
    )
    if await cursor.fetchone() is not None:
        raise SchemaRepairError(
            "plan_revisions has idempotency keys without request fingerprints; "
            "retries cannot be verified. Restore the fingerprints from a trusted "
            "source or migrate the affected keys after a manual audit; startup "
            "will not infer them."
        )


async def validate_plan_revisions_shape(db: aiosqlite.Connection) -> None:
    """Validate the full canonical ``plan_revisions`` shape without writing."""
    table_sql = await _table_sql(db)
    if table_sql is None:
        raise SchemaRepairError(
            "plan_revisions table is missing; cannot verify auditable plan revisions"
        )

    rows = await column_rows(db, TABLE)
    columns = column_map(rows)
    unexpected = sorted(
        str(row[1]) for row in rows if identifier_key(str(row[1])) not in _REQUIRED_COLUMNS
    )
    if unexpected:
        raise SchemaRepairError("plan_revisions has unexpected columns: " + ", ".join(unexpected))
    for spec in _COLUMNS:
        row = columns.get(spec.name)
        if row is None:
            raise SchemaRepairError(f"plan_revisions is missing required column {spec.name}")
        _validate_column(spec, row)

    _validate_table_constraints(table_sql)
    await _validate_foreign_keys(db)
    await _validate_indexes(db)
    await _validate_rows(db)
    await _validate_idempotency_fingerprints(db)


async def repair_plan_revisions_shape(db: aiosqlite.Connection) -> None:
    """Add only missing safe legacy columns, then validate the full shape.

    The caller must own a write transaction. Validation runs again after the
    additive DDL; any failure propagates so the caller can roll back every
    statement and leave the database unchanged.
    """
    table_sql = await _table_sql(db)
    if table_sql is None:
        raise SchemaRepairError(
            "plan_revisions table is missing; refusing to fabricate revision history"
        )

    columns = column_map(await column_rows(db, TABLE))
    missing = [spec.name for spec in _COLUMNS if spec.name not in columns]
    unsafe = [name for name in missing if name not in _SAFE_REPAIR_COLUMNS]
    if unsafe:
        raise SchemaRepairError(
            "plan_revisions is missing required columns that cannot be repaired "
            "safely: " + ", ".join(unsafe)
        )

    if "warnings_json" in missing:
        cursor = await db.execute("SELECT 1 FROM plan_revisions LIMIT 1")
        if await cursor.fetchone() is not None:
            raise SchemaRepairError(
                "plan_revisions is missing warnings_json while stored revisions exist; "
                "historical warnings cannot be proven absent. Restore warnings_json "
                "from a trusted source or migrate after a manual audit; startup will "
                "not add a default that invents warning history."
            )

    if "request_fingerprint" in missing:
        cursor = await db.execute(
            "SELECT 1 FROM plan_revisions WHERE idempotency_key IS NOT NULL LIMIT 1"
        )
        if await cursor.fetchone() is not None:
            raise SchemaRepairError(
                "plan_revisions is missing request_fingerprint while stored revisions "
                "use idempotency keys; retries cannot be verified. Restore the "
                "fingerprints from a trusted source or migrate the affected keys "
                "after a manual audit; startup will not infer them."
            )

    for spec in _COLUMNS:
        if spec.name not in missing:
            continue
        definition = _SAFE_REPAIR_COLUMNS[spec.name]
        await db.execute(f"ALTER TABLE {TABLE} ADD COLUMN {spec.name} {definition}")

    await validate_plan_revisions_shape(db)
