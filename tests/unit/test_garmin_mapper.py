from datetime import UTC, date, datetime

from pacebase.adapters.garmin.mapper import map_activity, map_wellness


def test_activity_mapping_keeps_missing_training_load_and_normalizes_type() -> None:
    activity = map_activity(
        {
            "activityId": 12,
            "startTimeGMT": "2026-01-02 10:00:00",
            "activityType": {"typeKey": "running"},
            "distance": 5000,
            "averageHR": 140,
        }
    )
    assert activity.identity == ("garmin", "12")
    assert activity.start_time == datetime(2026, 1, 2, 10, tzinfo=UTC)
    assert activity.category == "running"
    assert activity.distance == 5000
    assert activity.training_load is None


def test_wellness_keeps_zero_and_overnight_hrv_type() -> None:
    wellness = map_wellness(
        {
            "id": "2026-01-02",
            "summary": {"heartRate": {"restingValue": 50}, "stress": {"avgLevel": 0}},
            "sleep": {"sleepTimeSeconds": 28800},
            "hrv": {"lastNightAvg": 44},
        }
    )
    assert wellness.date == date(2026, 1, 2)
    assert wellness.sleep_duration == 8
    assert wellness.stress == 0
    assert wellness.hrv == 44
    assert wellness.hrv_type == "garmin_overnight_average"
    assert map_wellness({"id": "2026-01-02", "hrv": {"weeklyAvg": 44}}).hrv_type is None
