"""Add nullable fitness measurements without inventing historical values."""

import aiosqlite

ACTIVITY_COLUMNS = dict.fromkeys(
    [
        "garmin_training_load",
        "aerobic_training_effect",
        "anaerobic_training_effect",
        "avg_running_cadence_spm",
        "max_running_cadence_spm",
        "avg_power_watts",
        "max_power_watts",
        "normalized_power_watts",
        "avg_activity_respiration_bpm",
        "min_activity_respiration_bpm",
        "max_activity_respiration_bpm",
        "activity_body_battery_change",
        "avg_ground_contact_time_ms",
        "avg_vertical_oscillation_mm",
    ],
    "REAL",
)
ACTIVITY_COLUMNS["training_effect_label"] = "TEXT"
WELLNESS_COLUMNS = {
    **dict.fromkeys(
        [
            "body_battery_min",
            "body_battery_max",
            "body_battery_charged",
            "body_battery_drained",
            "body_battery_latest",
            "daily_steps",
            "daily_moderate_intensity_minutes",
            "daily_vigorous_intensity_minutes",
            "sleep_deep_seconds",
            "sleep_light_seconds",
            "sleep_rem_seconds",
            "sleep_awake_seconds",
            "sleep_unmeasurable_seconds",
            "sleep_awake_count",
        ],
        "INTEGER",
    ),
    **dict.fromkeys(
        [
            "sleep_average_stress",
            "hrv_weekly_average",
            "hrv_overnight_5min_high",
            "hrv_baseline_low_upper",
            "hrv_baseline_balanced_low",
            "hrv_baseline_balanced_upper",
            "daily_respiration_avg_bpm",
            "daily_respiration_min_bpm",
            "daily_respiration_max_bpm",
            "daily_spo2_avg_percent",
            "daily_spo2_min_percent",
            "daily_spo2_latest_percent",
            "sleep_respiration_avg_bpm",
            "sleep_respiration_min_bpm",
            "sleep_respiration_max_bpm",
            "sleep_spo2_avg_percent",
            "sleep_spo2_min_percent",
            "sleep_spo2_max_percent",
        ],
        "REAL",
    ),
    "sleep_quality_qualifier": "TEXT",
}


async def apply_v15_schema(db: aiosqlite.Connection) -> None:
    """Add optional measurements inside the caller's migration transaction."""
    for table, columns in (("activities", ACTIVITY_COLUMNS), ("daily_wellness", WELLNESS_COLUMNS)):
        for name, kind in columns.items():
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
