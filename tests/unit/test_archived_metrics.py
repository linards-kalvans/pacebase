import json

from pacebase.adapters.garmin.metrics import activity_metrics, wellness_metrics
from pacebase.domain.archived_metrics import ARCHIVED_ACTIVITY, ARCHIVED_WELLNESS


def test_archived_metrics_preserve_zero_and_restrict_weight_data():
    a = activity_metrics({"movingDuration": 0, "hrTimeInZone_1": 60})
    w = wellness_metrics(
        {
            "summary": {"stress": {"lowStressDurationInMillis": 0}},
            "weight": {
                "allWeightMetrics": [{"weight": 70000, "timestampGMT": 123, "userProfilePk": 42}]
            },
            "hrv": {"status": "BALANCED"},
        }
    )
    assert set(ARCHIVED_ACTIVITY) <= a.keys()
    assert set(ARCHIVED_WELLNESS) <= w.keys()
    assert a["moving_duration_s"] == 0 and a["hr_zone_1_seconds"] == 60
    assert w["stress_low_ms"] == 0 and w["garmin_hrv_status"] == "BALANCED"
    assert json.loads(w["weight_entries_json"]) == [{"weight": 70, "timestampGMT": 123}]


def test_absent_archived_fields_are_null():
    assert all(
        value is None for key, value in activity_metrics({}).items() if key in ARCHIVED_ACTIVITY
    )
    assert all(
        value is None for key, value in wellness_metrics({}).items() if key in ARCHIVED_WELLNESS
    )


def test_single_archived_weigh_in_and_timestamp():
    values = wellness_metrics(
        {
            "weight": {
                "latestWeight": {"weight": 72000, "weightDelta": -200, "userProfilePk": 555},
                "numOfWeightEntries": 1,
                "allWeightMetrics": [],
            },
            "sleep": {
                "sleepStartTimestampGMT": 0,
                "sleepScores": {"stress": {"qualifierKey": "GOOD"}},
            },
        }
    )
    assert json.loads(values["weight_entries_json"]) == [{"weight": 72, "weightDelta": -0.2}]
    assert values["weight_delta_kg"] == -0.2
    assert values["sleep_start_gmt"] == "1970-01-01T00:00:00+00:00"
    assert values["sleep_stress_score"] is None
    assert values["sleep_stress_qualifier"] == "GOOD"
