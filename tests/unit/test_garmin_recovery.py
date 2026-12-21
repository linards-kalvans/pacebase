from datetime import date, timedelta

from pacebase.analytics.recovery import calculate_recovery


def test_garmin_baseline_missingness_and_zero():
    today = date(2026, 12, 19)
    rows = [
        {"date": today, "metrics": {"body_battery_charged": 0}},
        {"date": today - timedelta(days=1), "metrics": {"body_battery_charged": 20}},
        {"date": today - timedelta(days=2), "metrics": {"body_battery_charged": 40}},
    ]
    metric = calculate_recovery(rows, today=today).garmin_metrics["body_battery_charged"]
    assert metric == {
        "latest": 0.0,
        "baseline_mean": 30.0,
        "deviation": -30.0,
        "sample_count": 3,
        "missing_days": 25,
    }
