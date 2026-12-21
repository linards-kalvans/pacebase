"""Normalize additional Garmin summary measurements without inferring missing values."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

ACTIVITY_FIELDS = {
    "garmin_training_load": ("activityTrainingLoad",),
    "aerobic_training_effect": ("aerobicTrainingEffect",),
    "anaerobic_training_effect": ("anaerobicTrainingEffect",),
    "avg_running_cadence_spm": ("averageRunningCadenceInStepsPerMinute",),
    "max_running_cadence_spm": ("maxRunningCadenceInStepsPerMinute",),
    "avg_power_watts": ("avgPower",),
    "max_power_watts": ("maxPower",),
    "normalized_power_watts": ("normPower",),
    "avg_activity_respiration_bpm": ("avgRespirationRate",),
    "min_activity_respiration_bpm": ("minRespirationRate",),
    "max_activity_respiration_bpm": ("maxRespirationRate",),
    "activity_body_battery_change": ("differenceBodyBattery",),
    "avg_ground_contact_time_ms": ("avgGroundContactTime",),
    "avg_vertical_oscillation_mm": ("avgVerticalOscillation",),
}
WELLNESS_FIELDS = {
    "body_battery_min": ("summary", "bodyBattery", "minValue"),
    "body_battery_max": ("summary", "bodyBattery", "maxValue"),
    "body_battery_charged": ("summary", "bodyBattery", "chargedValue"),
    "body_battery_drained": ("summary", "bodyBattery", "drainedValue"),
    "body_battery_latest": ("summary", "bodyBattery", "latestValue"),
    "daily_steps": ("summary", "movement", "steps", "value"),
    "daily_moderate_intensity_minutes": ("summary", "intensityMinutes", "moderate"),
    "daily_vigorous_intensity_minutes": ("summary", "intensityMinutes", "vigorous"),
    "sleep_deep_seconds": ("sleep", "deepSleepSeconds"),
    "sleep_light_seconds": ("sleep", "lightSleepSeconds"),
    "sleep_rem_seconds": ("sleep", "remSleepSeconds"),
    "sleep_awake_seconds": ("sleep", "awakeSleepSeconds"),
    "sleep_unmeasurable_seconds": ("sleep", "unmeasurableSleepSeconds"),
    "sleep_awake_count": ("sleep", "awakeCount"),
    "sleep_average_stress": ("sleep", "avgSleepStress"),
    "hrv_weekly_average": ("hrv", "weeklyAvg"),
    "hrv_overnight_5min_high": ("hrv", "lastNight5MinHigh"),
    "hrv_baseline_low_upper": ("hrv", "baseline", "lowUpper"),
    "hrv_baseline_balanced_low": ("hrv", "baseline", "balancedLow"),
    "hrv_baseline_balanced_upper": ("hrv", "baseline", "balancedUpper"),
    "daily_respiration_avg_bpm": ("summary", "respiration", "avgValue"),
    "daily_respiration_min_bpm": ("summary", "respiration", "minValue"),
    "daily_respiration_max_bpm": ("summary", "respiration", "maxValue"),
    "daily_spo2_avg_percent": ("summary", "pulseOx", "avgValue"),
    "daily_spo2_min_percent": ("summary", "pulseOx", "minValue"),
    "daily_spo2_latest_percent": ("summary", "pulseOx", "latestValue"),
    "sleep_respiration_avg_bpm": ("sleep", "averageRespirationValue"),
    "sleep_respiration_min_bpm": ("sleep", "lowestRespirationValue"),
    "sleep_respiration_max_bpm": ("sleep", "highestRespirationValue"),
    "sleep_spo2_avg_percent": ("sleep", "averageSpO2Value"),
    "sleep_spo2_min_percent": ("sleep", "lowestSpO2Value"),
    "sleep_spo2_max_percent": ("sleep", "highestSpO2Value"),
}
TEXT_FIELDS = {"sleep_quality_qualifier": ("sleep", "sleepScores", "overall", "qualifierKey")}


def _get(payload: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    value: Any = payload
    for key in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    return value


def _numeric(
    payload: Mapping[str, Any], fields: Mapping[str, tuple[str, ...]]
) -> dict[str, int | float | str | None]:
    result: dict[str, int | float | str | None] = {}
    for key, path in fields.items():
        value = _get(payload, path)
        result[key] = (
            value
            if not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(value)
            else None
        )
    return result


def activity_metrics(payload: Mapping[str, Any]) -> dict[str, int | float | str | None]:
    result = _numeric(payload, ACTIVITY_FIELDS)
    vertical = result["avg_vertical_oscillation_mm"]
    if isinstance(vertical, (int, float)):
        result["avg_vertical_oscillation_mm"] = vertical * 10
    label = payload.get("trainingEffectLabel")
    result["training_effect_label"] = label if isinstance(label, str) else None
    return result


def wellness_metrics(payload: Mapping[str, Any]) -> dict[str, int | float | str | None]:
    result = _numeric(payload, WELLNESS_FIELDS)
    for key, path in TEXT_FIELDS.items():
        value = _get(payload, path)
        result[key] = value if isinstance(value, str) else None
    return result
