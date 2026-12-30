"""Separate sport records and per-day, per-sport VO2 max."""

import aiosqlite


async def apply_v18_schema(db: aiosqlite.Connection) -> None:
    await db.execute("""CREATE TABLE sport_records(
        activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
        sport TEXT NOT NULL, position INTEGER NOT NULL, payload_json TEXT NOT NULL,
        PRIMARY KEY(activity_id,sport,position))""")
    await db.execute("""CREATE TABLE sport_vo2max(
        day TEXT NOT NULL,sport TEXT NOT NULL,vo2max REAL NOT NULL, observed_at TEXT NOT NULL,
        PRIMARY KEY(day,sport))""")
    await db.execute("""CREATE TABLE sport_vo2_snapshots(
        day TEXT PRIMARY KEY, observed_at TEXT NOT NULL)""")
    # Keep historical running series usable before filling other sports.
    await db.execute("""INSERT INTO sport_vo2max SELECT date,'running',vo2max,'' FROM daily_wellness
        WHERE vo2max IS NOT NULL AND EXISTS (SELECT 1 FROM activities WHERE source='garmin')""")
    await db.execute("""UPDATE activities SET avg_running_cadence_spm=NULL,max_running_cadence_spm=NULL
        WHERE source='garmin' AND lower(type) IN ('ride','mountainbike','virtualride','gravelride')""")
