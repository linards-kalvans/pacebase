"""Dataset attempt failure-column repair — v11 schema.

Some real v10 databases carry ``dataset_sync_attempts.error_summary`` while
the repositories read and write ``error_reason``. A normally migrated v10
database already has ``error_reason``. Both shapes are valid inputs to this
step, which converges them on ``error_reason`` without dropping stored values.

The column state is inspected inside the migration transaction:
``error_summary`` only is renamed and its data moves with the column;
``error_reason`` only is a no-op; both together or neither means the database
does not match either known shape and the step fails loudly. The exception
aborts the transaction, so neither the ``user_version`` nor the schema changes.
"""

from __future__ import annotations

import string

import aiosqlite

from pacebase.domain.errors import SchemaRepairError

TABLE = "dataset_sync_attempts"
LEGACY_COLUMN = "error_summary"
EXPECTED_COLUMN = "error_reason"

# SQLite compares identifiers with an ASCII-only case fold: bytes above 0x7F
# are compared verbatim. Python's ``lower()``/``casefold()`` would fold
# characters such as U+017F LATIN SMALL LETTER LONG S onto ASCII, which SQLite
# does not, so only A-Z are mapped.
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def sqlite_identifier_key(name: str) -> str:
    """Return the comparison key SQLite uses for identifiers."""
    return name.translate(_ASCII_LOWER)


async def _column_names(db: aiosqlite.Connection) -> dict[str, str]:
    """Map SQLite identifier keys to stored column names.

    A database may expose ``Error_Summary`` or ``ERROR_REASON`` and still
    treat it as the same column as every unquoted query. Non-ASCII lookalikes
    stay distinct, as they are to SQLite. Ambiguous variants of one name cannot
    exist (SQLite rejects duplicate column names), but they are rejected
    explicitly rather than silently collapsed.
    """
    cursor = await db.execute(f"PRAGMA table_info({TABLE})")
    names: dict[str, str] = {}
    for row in await cursor.fetchall():
        stored = str(row[1])
        key = sqlite_identifier_key(stored)
        existing = names.get(key)
        if existing is not None and existing != stored:
            raise SchemaRepairError(
                f"{TABLE} has conflicting column spellings {existing!r} and {stored!r}"
            )
        names[key] = stored
    return names


async def apply_v11_schema(db: aiosqlite.Connection) -> None:
    """Converge the dataset attempt failure column on ``error_reason``."""
    columns = await _column_names(db)
    if not columns:
        raise SchemaRepairError(
            f"{TABLE} is missing; expected {EXPECTED_COLUMN} or {LEGACY_COLUMN}"
        )
    legacy = columns.get(LEGACY_COLUMN)
    expected = columns.get(EXPECTED_COLUMN)
    if legacy is not None and expected is not None:
        raise SchemaRepairError(
            f"{TABLE} has both {LEGACY_COLUMN} and {EXPECTED_COLUMN}; "
            "refusing to guess which column holds the failure reason"
        )
    if legacy is None and expected is None:
        raise SchemaRepairError(
            f"{TABLE} has neither {LEGACY_COLUMN} nor {EXPECTED_COLUMN}; "
            "refusing to add a failure column without stored data"
        )
    if expected is not None:
        return
    await db.execute(f'ALTER TABLE {TABLE} RENAME COLUMN "{legacy}" TO {EXPECTED_COLUMN}')
