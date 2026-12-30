"""Add run detail projections without rewriting existing activity identities."""

import aiosqlite


async def apply_v17_schema(db: aiosqlite.Connection) -> None:
    await db.execute("ALTER TABLE activities ADD COLUMN provider_type TEXT")
    await db.execute("ALTER TABLE activities ADD COLUMN parent_external_id TEXT")
    await db.execute("CREATE INDEX idx_activity_parent ON activities(source,parent_external_id)")
    await db.execute(
        "CREATE INDEX idx_raw_lookup ON raw_payloads(source,entity_type,entity_external_id,id)"
    )
    await db.execute("""CREATE VIEW counted_activities AS SELECT a.* FROM activities a
        WHERE NOT EXISTS (SELECT 1 FROM activities child WHERE child.source=a.source
        AND child.parent_external_id=a.external_id)""")
    from pacebase.adapters.sqlite.fit import apply_fit_schema
    from pacebase.adapters.sqlite.repair import apply_repair_schema
    from pacebase.adapters.sqlite.zones import apply_zone_schema

    await apply_fit_schema(db)
    await apply_repair_schema(db)
    await apply_zone_schema(db)
