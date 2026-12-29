"""Normalize additional Garmin summary measurements without inferring missing values."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from pacebase.adapters.garmin.mapper import garmin_weight_kg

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
ARCHIVED_ACTIVITY_PATHS = {
    "moving_duration_s": ("movingDuration",),
    "elapsed_duration_s": ("elapsedDuration",),
    "elevation_loss_m": ("elevationLoss",),
    "activity_calories": ("calories",),
    "activity_steps": ("steps",),
    "avg_stride_length_cm": ("avgStrideLength",),
    "lap_count": ("lapCount",),
    "activity_vo2max": ("vO2MaxValue",),
    "max_speed_mps": ("maxSpeed",),
    **{f"hr_zone_{i}_seconds": (f"hrTimeInZone_{i}",) for i in range(1, 6)},
}
ARCHIVED_WELLNESS_PATHS = {
    "daily_active_calories": ("summary", "calories", "burnedActive"),
    "daily_resting_calories": ("summary", "calories", "burnedResting"),
    "daily_hr_min": ("summary", "heartRate", "minValue"),
    "daily_hr_max": ("summary", "heartRate", "maxValue"),
    "daily_floors_ascended": ("summary", "movement", "floorsAscended", "value"),
    "daily_floors_descended": ("summary", "movement", "floorsDescended", "value"),
    "hydration_consumed_ml": ("summary", "hydration", "consumedInFractionalMl"),
    "hydration_goal_ml": ("summary", "hydration", "goalInFractionalMl"),
    "stress_rest_ms": ("summary", "stress", "restDurationInMillis"),
    "stress_low_ms": ("summary", "stress", "lowStressDurationInMillis"),
    "stress_medium_ms": ("summary", "stress", "mediumStressDurationInMillis"),
    "stress_high_ms": ("summary", "stress", "highStressDurationInMillis"),
    "nap_seconds": ("sleep", "napTimeSeconds"),
    "weight_min_kg": ("weight", "minWeight"),
    "weight_max_kg": ("weight", "maxWeight"),
    "weight_delta_kg": ("weight", "latestWeight", "weightDelta"),
    "weight_entry_count": ("weight", "numOfWeightEntries"),
}
ARCHIVED_TEXT_PATHS: dict[str, tuple[str, ...]] = {
    "sleep_start_gmt": ("sleep", "sleepStartTimestampGMT"),
    "sleep_end_gmt": ("sleep", "sleepEndTimestampGMT"),
    "garmin_hrv_status": ("hrv", "status"),
    "garmin_hrv_feedback": ("hrv", "feedbackPhrase"),
}
SLEEP_COMPONENTS = {
    "awake_count": "awakeCount",
    "deep_percentage": "deepPercentage",
    "light_percentage": "lightPercentage",
    "rem_percentage": "remPercentage",
    "restlessness": "restlessness",
    "stress": "stress",
    "total_duration": "totalDuration",
}
for _name, _provider_key in SLEEP_COMPONENTS.items():
    ARCHIVED_WELLNESS_PATHS[f"sleep_{_name}_score"] = (
        "sleep",
        "sleepScores",
        _provider_key,
        "value",
    )
    ARCHIVED_TEXT_PATHS[f"sleep_{_name}_qualifier"] = (
        "sleep",
        "sleepScores",
        _provider_key,
        "qualifierKey",
    )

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
    result.update(_numeric(payload, ARCHIVED_ACTIVITY_PATHS))
    vertical = result["avg_vertical_oscillation_mm"]
    if isinstance(vertical, (int, float)):
        result["avg_vertical_oscillation_mm"] = vertical * 10
    label = payload.get("trainingEffectLabel")
    result["training_effect_label"] = label if isinstance(label, str) else None
    return result


def wellness_metrics(payload: Mapping[str, Any]) -> dict[str, int | float | str | None]:
    result = _numeric(payload, WELLNESS_FIELDS)
    result.update(_numeric(payload, ARCHIVED_WELLNESS_PATHS))
    for key, path in ARCHIVED_TEXT_PATHS.items():
        value = _get(payload, path)
        if key in {"sleep_start_gmt", "sleep_end_gmt"}:
            try:
                result[key] = (
                    datetime.fromtimestamp(value / 1000, UTC).isoformat()
                    if (
                        isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and math.isfinite(value)
                    )
                    else None
                )
            except OverflowError, OSError, ValueError:
                result[key] = None
        else:
            result[key] = value if isinstance(value, str) else None
    # Archived ranges can contain grams or kilograms. Delta uses latest weight units.
    raw_latest = _get(payload, ("weight", "latestWeight", "weight"))
    factor = 1000 if isinstance(raw_latest, (int, float)) and abs(raw_latest) > 1000 else 1
    for key in ("weight_min_kg", "weight_max_kg", "weight_delta_kg"):
        value = result[key]
        if isinstance(value, (int, float)):
            result[key] = value / factor if key == "weight_delta_kg" else garmin_weight_kg(value)
    weigh_ins = _get(payload, ("weight", "allWeightMetrics"))
    # Older range responses omitted individual entries. Only reconstruct the
    # list when the provider explicitly reports exactly one measurement.
    if not weigh_ins and result["weight_entry_count"] == 1 and raw_latest is not None:
        weigh_ins = [_get(payload, ("weight", "latestWeight"))]
    if isinstance(weigh_ins, list):
        entries = []
        for item in weigh_ins:
            if not isinstance(item, Mapping):
                continue
            entry = {}
            for key in ("weight", "timestampGMT", "calendarDate", "weightDelta"):
                value = item.get(key)
                if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                    continue
                if isinstance(value, (int, float)) and not math.isfinite(value):
                    continue
                entry[key] = (
                    (garmin_weight_kg(value) if key == "weight" else value / factor)
                    if key in {"weight", "weightDelta"} and isinstance(value, (int, float))
                    else value
                )
            entries.append(entry)
        result["weight_entries_json"] = json.dumps(entries, allow_nan=False)
    else:
        result["weight_entries_json"] = None
    for key, text_path in TEXT_FIELDS.items():
        value = _get(payload, text_path)
        result[key] = value if isinstance(value, str) else None
    return result
