"""Small SQLite introspection helpers shared by schema validation modules."""

from __future__ import annotations

import string

import aiosqlite

_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def identifier_key(name: str) -> str:
    """Return the case-fold SQLite uses when comparing identifiers."""
    return name.translate(_ASCII_LOWER)


def normalized_sql(sql: str) -> str:
    """Uppercase and remove all whitespace for stable DDL fragment checks."""
    return "".join(sql.upper().split())


async def table_sql(db: aiosqlite.Connection, table: str) -> str | None:
    cursor = await db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'")
    for name, sql in await cursor.fetchall():
        if identifier_key(str(name)) == identifier_key(table):
            return "" if sql is None else str(sql)
    return None


async def column_rows(db: aiosqlite.Connection, table: str) -> list[tuple[object, ...]]:
    cursor = await db.execute(f"PRAGMA table_info({table})")
    return [tuple(row) for row in await cursor.fetchall()]


def column_map(rows: list[tuple[object, ...]]) -> dict[str, tuple[object, ...]]:
    return {identifier_key(str(row[1])): row for row in rows}


async def index_rows(db: aiosqlite.Connection, table: str) -> list[tuple[object, ...]]:
    cursor = await db.execute(f"PRAGMA index_list({table})")
    return [tuple(row) for row in await cursor.fetchall()]


async def index_columns(
    db: aiosqlite.Connection,
    index_name: str,
) -> tuple[tuple[str, bool], ...]:
    escaped = index_name.replace('"', '""')
    cursor = await db.execute(f'PRAGMA index_xinfo("{escaped}")')
    columns: list[tuple[str, bool]] = []
    for row in await cursor.fetchall():
        # key=0 is the rowid auxiliary column of a normal SQLite index.
        if int(str(row[5])) != 1:
            continue
        columns.append((identifier_key(str(row[2])), bool(int(str(row[3])))))
    return tuple(columns)


async def index_sql(db: aiosqlite.Connection, index_name: str) -> str | None:
    cursor = await db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
        (index_name,),
    )
    row = await cursor.fetchone()
    if row is None or row[0] is None:
        return None
    return str(row[0])
