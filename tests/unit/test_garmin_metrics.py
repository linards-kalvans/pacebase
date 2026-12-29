from pacebase.adapters.garmin.metrics import (
    ACTIVITY_FIELDS,
    TEXT_FIELDS,
    WELLNESS_FIELDS,
    activity_metrics,
    wellness_metrics,
)
from pacebase.domain.archived_metrics import ARCHIVED_ACTIVITY, ARCHIVED_WELLNESS


def test_activity_metrics_preserve_zero_and_reject_invalid_values():
    result = activity_metrics(
        {"activityTrainingLoad": 0, "avgPower": float("nan"), "maxPower": True}
    )
    assert result["garmin_training_load"] == 0
    assert result["avg_power_watts"] is None
    assert result["max_power_watts"] is None
    assert set(result) == set(ACTIVITY_FIELDS) | set(ARCHIVED_ACTIVITY) | {"training_effect_label"}


def test_wellness_metrics_map_nested_data_and_missing_values():
    result = wellness_metrics(
        {
            "summary": {
                "bodyBattery": {"chargedValue": 0, "latestValue": 48},
                "movement": {"steps": {"value": 5000}},
                "respiration": {"avgValue": 14},
                "pulseOx": {"avgValue": 97},
            },
            "sleep": {
                "deepSleepSeconds": 3000,
                "sleepScores": {"overall": {"qualifierKey": "GOOD"}},
                "averageSpO2Value": 96,
            },
            "hrv": {"lastNight5MinHigh": 67, "baseline": {"balancedLow": 35}},
        }
    )
    assert result["body_battery_charged"] == 0
    assert result["body_battery_latest"] == 48
    assert result["daily_steps"] == 5000
    assert result["daily_respiration_avg_bpm"] == 14
    assert result["daily_spo2_avg_percent"] == 97
    assert result["sleep_deep_seconds"] == 3000
    assert result["sleep_quality_qualifier"] == "GOOD"
    assert result["sleep_spo2_avg_percent"] == 96
    assert result["hrv_overnight_5min_high"] == 67
    assert result["hrv_baseline_balanced_low"] == 35
    assert result["sleep_rem_seconds"] is None
    assert set(result) == set(WELLNESS_FIELDS) | set(TEXT_FIELDS) | set(ARCHIVED_WELLNESS)


def test_running_dynamics_and_training_label():
    result = activity_metrics(
        {
            "avgGroundContactTime": 230,
            "avgVerticalOscillation": 8.5,
            "trainingEffectLabel": "AEROBIC_BASE",
        }
    )
    assert result["avg_ground_contact_time_ms"] == 230
    assert result["avg_vertical_oscillation_mm"] == 85
    assert result["training_effect_label"] == "AEROBIC_BASE"
