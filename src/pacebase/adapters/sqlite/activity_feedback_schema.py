"""Canonical shape checks for the locally authored activity feedback table.

Some databases carry an older ``activity_feedback`` table without
``perceived_difficulty``, ``enjoyment`` and ``discomfort_notes`` and with a
stricter content CHECK that only accepts ``session_rpe`` or ``notes``. Adding
the nullable columns alone cannot restore the canonical v9 behaviour because the
stricter CHECK would still reject feedback expressed through the new fields.

The only unambiguous repair is a table rebuild to the canonical v9 definition.
It is allowed only when the existing DDL matches a known legacy definition
exactly, so an unrecognized extra constraint cannot be silently dropped. Any
inbound foreign key, trigger attached to the table, or trigger body that
references it also blocks the rebuild because dropping the table could cascade
child rows or discard trigger semantics. Any other drift fails closed; no
constraint is silently dropped or weakened.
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
from pacebase.adapters.sqlite.schema_v9 import V9_SCHEMA_STATEMENTS
from pacebase.domain.errors import SchemaRepairError

TABLE = "activity_feedback"
_REBUILT_TABLE = "activity_feedback_rebuilt"


@dataclass(frozen=True)
class _Column:
    name: str
    type: str
    not_null: bool
    default: str | None
    primary_key: bool


_COLUMNS: tuple[_Column, ...] = (
    _Column("id", "INTEGER", False, None, True),
    _Column("activity_source", "TEXT", False, None, False),
    _Column("external_activity_id", "TEXT", False, None, False),
    _Column("planned_workout_id", "INTEGER", False, None, False),
    _Column("is_untracked", "INTEGER", True, "0", False),
    _Column("session_rpe", "INTEGER", False, None, False),
    _Column("perceived_difficulty", "INTEGER", False, None, False),
    _Column("enjoyment", "INTEGER", False, None, False),
    _Column("discomfort_notes", "TEXT", False, None, False),
    _Column("notes", "TEXT", False, None, False),
    _Column("created_at", "TEXT", True, None, False),
    _Column("updated_at", "TEXT", True, None, False),
)

_REQUIRED_COLUMNS = {column.name for column in _COLUMNS}
_SAFE_MISSING_COLUMNS = {
    "perceived_difficulty",
    "enjoyment",
    "discomfort_notes",
}

_PER_COLUMN_CHECKS: dict[str, str] = {
    "is_untracked": "CHECK(IS_UNTRACKEDIN(0,1))",
    "session_rpe": "CHECK(SESSION_RPEISNULLORSESSION_RPEBETWEEN0AND10)",
    "perceived_difficulty": ("CHECK(PERCEIVED_DIFFICULTYISNULLORPERCEIVED_DIFFICULTYBETWEEN1AND5)"),
    "enjoyment": "CHECK(ENJOYMENTISNULLORENJOYMENTBETWEEN1AND5)",
}

_STRUCTURAL_CHECKS: tuple[str, ...] = (
    (
        "CHECK((ACTIVITY_SOURCEISNOTNULLANDEXTERNAL_ACTIVITY_IDISNOTNULL)"
        "OR(IS_UNTRACKED=1ANDPLANNED_WORKOUT_IDISNOTNULL))"
    ),
    "CHECK(IS_UNTRACKED=0OR(ACTIVITY_SOURCEISNULLANDEXTERNAL_ACTIVITY_IDISNULL))",
)

_CANONICAL_CONTENT_CHECK = (
    "CHECK(SESSION_RPEISNOTNULLORPERCEIVED_DIFFICULTYISNOTNULL"
    "ORENJOYMENTISNOTNULLOR(NOTESISNOTNULLANDLENGTH(TRIM(NOTES))>0)"
    "OR(DISCOMFORT_NOTESISNOTNULLANDLENGTH(TRIM(DISCOMFORT_NOTES))>0))"
)

_KNOWN_LEGACY_CONTENT_CHECKS: tuple[str, ...] = (
    "CHECK(session_rpe IS NOT NULL OR (notes IS NOT NULL AND length(trim(notes)) > 0))",
    "CHECK(session_rpe IS NOT NULL OR notes IS NOT NULL)",
)

_CANONICAL_CREATE_SQL = next(
    statement
    for statement in V9_SCHEMA_STATEMENTS
    if "CREATE TABLE activity_feedback " in statement
)
_CANONICAL_INDEX_STATEMENTS = tuple(
    statement
    for statement in V9_SCHEMA_STATEMENTS
    if "CREATE" in statement
    and "INDEX idx_activity_feedback" in statement
    and "idempotency" not in statement
)

_REQUIRED_INDEXES: dict[str, tuple[tuple[str, bool], ...]] = {
    "idx_activity_feedback_identity": (
        ("activity_source", False),
        ("external_activity_id", False),
    ),
    "idx_activity_feedback_untracked": (("planned_workout_id", False),),
    "idx_activity_feedback_workout": (("planned_workout_id", False),),
    "idx_activity_feedback_created": (("created_at", False),),
}

_CANONICAL_INDEX_SQL: dict[str, str] = {}
for statement in _CANONICAL_INDEX_STATEMENTS:
    normalized = normalized_sql(statement)
    for index_name in _REQUIRED_INDEXES:
        if f"INDEX{index_name.upper()}ON" in normalized:
            _CANONICAL_INDEX_SQL[index_name] = normalized


def _legacy_column_definition(spec: _Column) -> str:
    if spec.name == "is_untracked":
        return "is_untracked INTEGER NOT NULL DEFAULT 0 CHECK(is_untracked IN (0, 1))"
    if spec.name == "session_rpe":
        return "session_rpe INTEGER CHECK(session_rpe IS NULL OR session_rpe BETWEEN 0 AND 10)"
    if spec.name == "perceived_difficulty":
        return (
            "perceived_difficulty INTEGER CHECK("
            "perceived_difficulty IS NULL OR perceived_difficulty BETWEEN 1 AND 5)"
        )
    if spec.name == "enjoyment":
        return "enjoyment INTEGER CHECK(enjoyment IS NULL OR enjoyment BETWEEN 1 AND 5)"
    definition = f"{spec.name} {spec.type}"
    if spec.primary_key:
        definition += " PRIMARY KEY"
    if spec.not_null:
        definition += " NOT NULL"
    if spec.default is not None:
        definition += f" DEFAULT {spec.default}"
    return definition


def _expected_legacy_table_sql(missing: set[str], content_check: str) -> str:
    """Return the exact normalized legacy DDL accepted for a rebuild."""
    definitions = [_legacy_column_definition(spec) for spec in _COLUMNS if spec.name not in missing]
    definitions.extend(_STRUCTURAL_CHECKS)
    definitions.append(content_check)
    return normalized_sql("CREATE TABLE activity_feedback (" + ", ".join(definitions) + ")")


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
            f"activity_feedback column {actual_name!r} has unexpected metadata; "
            f"expected {spec.name} ({spec.type}, not_null={spec.not_null}, "
            f"default={spec.default!r}, primary_key={spec.primary_key})"
        )


def _validate_present_columns(
    columns: dict[str, tuple[object, ...]],
    *,
    allow_missing: bool,
) -> list[str]:
    unexpected = sorted(str(row[1]) for key, row in columns.items() if key not in _REQUIRED_COLUMNS)
    if unexpected:
        raise SchemaRepairError(
            "activity_feedback has unexpected columns: " + ", ".join(unexpected)
        )
    missing = [spec.name for spec in _COLUMNS if spec.name not in columns]
    if missing and not allow_missing:
        raise SchemaRepairError("activity_feedback is missing required column " + missing[0])
    if missing and any(name not in _SAFE_MISSING_COLUMNS for name in missing):
        raise SchemaRepairError(
            "activity_feedback is missing required columns that cannot be repaired "
            "safely: " + ", ".join(missing)
        )
    for spec in _COLUMNS:
        row = columns.get(spec.name)
        if row is not None:
            _validate_column(spec, row)
    return missing


def _validate_required_constraints(table_sql_text: str, present_columns: set[str]) -> None:
    normalized = normalized_sql(table_sql_text)
    for name, fragment in _PER_COLUMN_CHECKS.items():
        if name in present_columns and fragment not in normalized:
            raise SchemaRepairError(
                f"activity_feedback table definition is missing required CHECK for {name}"
            )
    for fragment in _STRUCTURAL_CHECKS:
        if fragment not in normalized:
            raise SchemaRepairError(
                "activity_feedback table definition is missing a required structural constraint"
            )


def _validate_canonical_constraints(table_sql_text: str) -> None:
    _validate_required_constraints(table_sql_text, _REQUIRED_COLUMNS)
    if _CANONICAL_CONTENT_CHECK not in normalized_sql(table_sql_text):
        raise SchemaRepairError(
            "activity_feedback table definition is missing the canonical content CHECK"
        )


async def _validate_indexes(db: aiosqlite.Connection) -> None:
    indexes = await index_rows(db, TABLE)
    named: dict[str, tuple[object, ...]] = {}
    for row in indexes:
        index_name = str(row[1])
        if str(row[3]) != "c":
            raise SchemaRepairError(
                f"activity_feedback has unexpected automatic index {index_name!r}"
            )
        named[identifier_key(index_name)] = row

    if set(named) != set(_REQUIRED_INDEXES):
        raise SchemaRepairError("activity_feedback indexes do not match the canonical v9 shape")

    for expected_name, expected_columns in _REQUIRED_INDEXES.items():
        row = named[expected_name]
        actual_name = str(row[1])
        if await index_columns(db, actual_name) != expected_columns:
            raise SchemaRepairError(
                f"activity_feedback index {expected_name!r} has unexpected columns"
            )
        actual_sql = await index_sql(db, actual_name)
        if actual_sql is None or normalized_sql(actual_sql) != _CANONICAL_INDEX_SQL[expected_name]:
            raise SchemaRepairError(
                f"activity_feedback index {expected_name!r} has an unexpected definition"
            )


async def _validate_no_foreign_keys(db: aiosqlite.Connection) -> None:
    cursor = await db.execute(f"PRAGMA foreign_key_list({TABLE})")
    if await cursor.fetchall():
        raise SchemaRepairError(
            "activity_feedback has unexpected foreign keys; refusing to rebuild it"
        )


async def _validate_no_inbound_references(db: aiosqlite.Connection) -> None:
    """Reject child foreign keys and triggers that a table rebuild would disturb."""
    cursor = await db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    for (name,) in await cursor.fetchall():
        child = str(name)
        if identifier_key(child) == TABLE:
            continue
        escaped = child.replace('"', '""')
        fk_cursor = await db.execute(f'PRAGMA foreign_key_list("{escaped}")')
        for row in await fk_cursor.fetchall():
            if identifier_key(str(row[2])) == TABLE:
                raise SchemaRepairError(
                    f"{child} references activity_feedback with a foreign key; "
                    "refusing to rebuild without losing child rows"
                )

    trigger_cursor = await db.execute(
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'trigger'"
    )
    trigger_pattern = re.compile(r"\bactivity_feedback\b", re.IGNORECASE)
    for name, tbl_name, sql in await trigger_cursor.fetchall():
        if identifier_key(str(tbl_name)) == TABLE or trigger_pattern.search(str(sql or "")):
            raise SchemaRepairError(
                f"trigger {str(name)!r} references activity_feedback; "
                "refusing to rebuild without preserving trigger semantics"
            )


async def validate_activity_feedback_shape(db: aiosqlite.Connection) -> None:
    """Validate the canonical v9 feedback table without writing."""
    table_sql_text = await table_sql(db, TABLE)
    if table_sql_text is None:
        raise SchemaRepairError("activity_feedback table is missing; cannot verify stored feedback")
    columns = column_map(await column_rows(db, TABLE))
    _validate_present_columns(columns, allow_missing=False)
    _validate_canonical_constraints(table_sql_text)
    await _validate_indexes(db)
    await _validate_no_foreign_keys(db)


def _canonical_row_predicate(missing: list[str]) -> str:
    terms = ["session_rpe IS NOT NULL"]
    if "perceived_difficulty" not in missing:
        terms.append("perceived_difficulty IS NOT NULL")
    if "enjoyment" not in missing:
        terms.append("enjoyment IS NOT NULL")
    terms.append("(notes IS NOT NULL AND length(trim(notes)) > 0)")
    if "discomfort_notes" not in missing:
        terms.append("(discomfort_notes IS NOT NULL AND length(trim(discomfort_notes)) > 0)")
    return " OR ".join(terms)


async def _validate_rows_survive_rebuild(
    db: aiosqlite.Connection,
    missing: list[str],
) -> None:
    predicate = _canonical_row_predicate(missing)
    cursor = await db.execute(f"SELECT 1 FROM activity_feedback WHERE NOT ({predicate}) LIMIT 1")
    if await cursor.fetchone() is not None:
        raise SchemaRepairError(
            "activity_feedback contains rows that would violate the canonical "
            "content constraint; refusing to rebuild it"
        )


async def repair_activity_feedback_shape(db: aiosqlite.Connection) -> None:
    """Rebuild only the recognized older v9 feedback shape, preserving all rows.

    The caller must own a write transaction. The rebuild is refused unless the
    existing columns, constraints and indexes are the known legacy shape and
    every row will satisfy the canonical content CHECK.
    """
    table_sql_text = await table_sql(db, TABLE)
    if table_sql_text is None:
        raise SchemaRepairError(
            "activity_feedback table is missing; refusing to fabricate feedback storage"
        )

    columns = column_map(await column_rows(db, TABLE))
    missing = _validate_present_columns(columns, allow_missing=True)
    present = set(columns)
    _validate_required_constraints(table_sql_text, present)

    normalized = normalized_sql(table_sql_text)
    if not missing and _CANONICAL_CONTENT_CHECK in normalized:
        # The table already has the canonical content CHECK; any failure is in
        # another constraint or index, which is not a recognized legacy shape.
        await validate_activity_feedback_shape(db)
        return

    expected_legacy_sql = {
        _expected_legacy_table_sql(set(missing), content_check)
        for content_check in _KNOWN_LEGACY_CONTENT_CHECKS
    }
    if normalized.replace('"', "") not in expected_legacy_sql:
        raise SchemaRepairError(
            "activity_feedback has an unrecognized constraint shape; refusing to rebuild it"
        )

    await _validate_indexes(db)
    await _validate_no_foreign_keys(db)
    await _validate_no_inbound_references(db)
    await _validate_rows_survive_rebuild(db, missing)

    rebuilt_sql = _CANONICAL_CREATE_SQL.replace(
        "CREATE TABLE activity_feedback",
        f"CREATE TABLE {_REBUILT_TABLE}",
        1,
    )
    await db.execute(rebuilt_sql)
    copied_columns = ", ".join(spec.name for spec in _COLUMNS if spec.name in present)
    await db.execute(
        f"INSERT INTO {_REBUILT_TABLE} ({copied_columns}) SELECT {copied_columns} FROM {TABLE}"
    )
    await db.execute(f"DROP TABLE {TABLE}")
    await db.execute(f"ALTER TABLE {_REBUILT_TABLE} RENAME TO {TABLE}")
    for statement in _CANONICAL_INDEX_STATEMENTS:
        await db.execute(statement)

    await validate_activity_feedback_shape(db)
