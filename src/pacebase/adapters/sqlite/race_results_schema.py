"""Canonical shape checks for the v14 race-result activity uniqueness index.

The v12 index constrained every linked activity identity, including retracted
results. Schema v14 replaces it with a partial index over live rows only, so a
corrected re-link can reuse the identity of its own tombstone. A version-current
database that still carries the v12 definition can be repaired unambiguously by
recreating the canonical index; creation itself fails safely if duplicate live
identities would make the new constraint unsatisfiable.
"""

from __future__ import annotations

import sqlite3

import aiosqlite

from pacebase.adapters.sqlite.schema_inspection import (
    column_map,
    column_rows,
    identifier_key,
    index_columns,
    index_sql,
    normalized_sql,
    table_sql,
)
from pacebase.adapters.sqlite.schema_v12 import V12_SCHEMA_STATEMENTS
from pacebase.adapters.sqlite.schema_v14 import V14_SCHEMA_STATEMENTS
from pacebase.domain.errors import SchemaRepairError

TABLE = "race_results"
INDEX_NAME = "idx_race_results_activity"
_EXPECTED_COLUMNS = (
    ("goal_id", False),
    ("activity_source", False),
    ("external_activity_id", False),
)


def _create_index_statement(statements: tuple[str, ...]) -> str:
    return next(
        statement
        for statement in statements
        if "CREATE UNIQUE INDEX" in statement and INDEX_NAME in statement
    )


_LEGACY_INDEX_SQL = normalized_sql(_create_index_statement(V12_SCHEMA_STATEMENTS))
_CANONICAL_INDEX_STATEMENT = _create_index_statement(V14_SCHEMA_STATEMENTS)
_CANONICAL_INDEX_SQL = normalized_sql(_CANONICAL_INDEX_STATEMENT)


async def _index_row(db: aiosqlite.Connection) -> tuple[object, ...] | None:
    cursor = await db.execute(f"PRAGMA index_list({TABLE})")
    for row in await cursor.fetchall():
        if identifier_key(str(row[1])) == INDEX_NAME:
            return tuple(row)
    return None


def _has_text_affinity(declared_type: str) -> bool:
    upper = declared_type.upper()
    if "INT" in upper:
        return False
    return any(token in upper for token in ("CHAR", "CLOB", "TEXT"))


async def _require_invalidated_column(db: aiosqlite.Connection) -> None:
    columns = column_map(await column_rows(db, TABLE))
    row = columns.get("invalidated_at")
    if row is None:
        raise SchemaRepairError(
            "race_results is missing invalidated_at; refusing to accept or rebuild "
            "the v14 live-row activity index"
        )
    declared_type = str(row[2]).strip()
    not_null = bool(int(str(row[3])))
    default = None if row[4] is None else str(row[4]).strip()
    primary_key = bool(int(str(row[5])))
    if not _has_text_affinity(declared_type) or not_null or default is not None or primary_key:
        raise SchemaRepairError(
            "race_results.invalidated_at must be a nullable TEXT-affinity column "
            f"without a default or primary key; found type={declared_type!r}, "
            f"not_null={not_null}, default={default!r}, primary_key={primary_key}"
        )


async def validate_race_results_activity_index(db: aiosqlite.Connection) -> None:
    """Validate that the activity uniqueness index has the v14 live-row shape."""
    if await table_sql(db, TABLE) is None:
        raise SchemaRepairError(
            "race_results table is missing; cannot verify race-result uniqueness"
        )
    await _require_invalidated_column(db)
    row = await _index_row(db)
    if row is None:
        raise SchemaRepairError(f"race_results is missing required index {INDEX_NAME!r}")
    if not bool(int(str(row[2]))) or not bool(int(str(row[4]))):
        raise SchemaRepairError(f"race_results index {INDEX_NAME!r} must be unique and partial")
    actual_name = str(row[1])
    if await index_columns(db, actual_name) != _EXPECTED_COLUMNS:
        raise SchemaRepairError(f"race_results index {INDEX_NAME!r} has unexpected columns")
    actual_sql = await index_sql(db, actual_name)
    if actual_sql is None or normalized_sql(actual_sql) != _CANONICAL_INDEX_SQL:
        raise SchemaRepairError(
            f"race_results index {INDEX_NAME!r} does not use the v14 live-row predicate"
        )


async def repair_race_results_activity_index(db: aiosqlite.Connection) -> None:
    """Replace only the recognized v12 index with the canonical v14 definition.

    The caller must own a write transaction. Unknown index shapes are refused so
    an unrelated constraint is never dropped.
    """
    if await table_sql(db, TABLE) is None:
        raise SchemaRepairError(
            "race_results table is missing; refusing to repair race-result uniqueness"
        )
    await _require_invalidated_column(db)
    row = await _index_row(db)
    if row is None:
        raise SchemaRepairError(
            f"race_results is missing required index {INDEX_NAME!r}; "
            "refusing to recreate an unknown constraint"
        )
    actual_sql = await index_sql(db, str(row[1]))
    if actual_sql is None or normalized_sql(actual_sql) != _LEGACY_INDEX_SQL:
        raise SchemaRepairError(
            f"race_results index {INDEX_NAME!r} has an unrecognized definition; "
            "refusing to replace it"
        )

    try:
        await db.execute(f"DROP INDEX {INDEX_NAME}")
        await db.execute(_CANONICAL_INDEX_STATEMENT)
    except sqlite3.IntegrityError as exc:
        raise SchemaRepairError(
            "race_results contains duplicate live activity identities; "
            "cannot create the v14 partial index"
        ) from exc

    await validate_race_results_activity_index(db)
