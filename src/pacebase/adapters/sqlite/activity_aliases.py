"""Read optional migration identity mappings."""

import aiosqlite


async def load_activity_aliases(db: aiosqlite.Connection) -> dict[tuple[str, str], tuple[str, str]]:
    cursor = await db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'activity_aliases'"
    )
    if await cursor.fetchone() is None:
        return {}
    cursor = await db.execute(
        "SELECT old_source, old_external_id, new_source, new_external_id FROM activity_aliases"
    )
    return {(row[0], row[1]): (row[2], row[3]) for row in await cursor.fetchall()}
