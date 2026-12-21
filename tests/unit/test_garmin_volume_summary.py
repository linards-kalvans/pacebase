from datetime import UTC, date, datetime
from types import SimpleNamespace

from pacebase.analytics.volume import calculate_garmin_summary


def test_summary_preserves_zero_and_separates_windows():
    a = [
        SimpleNamespace(
            start_time=datetime(2026, 12, 19, tzinfo=UTC), metrics={"aerobic_training_effect": 0}
        ),
        SimpleNamespace(
            start_time=datetime(2026, 12, 10, tzinfo=UTC), metrics={"aerobic_training_effect": 4}
        ),
    ]
    w = [
        SimpleNamespace(date=date(2026, 12, 19), metrics={"daily_moderate_intensity_minutes": 0}),
        SimpleNamespace(date=date(2026, 12, 10), metrics={"daily_moderate_intensity_minutes": 40}),
    ]
    result = calculate_garmin_summary(a, w, end_day=date(2026, 12, 19), tz=UTC)
    assert result["days_7"]["aerobic_training_effect"] == {"mean": 0, "sample_count": 1}
    assert result["days_28"]["aerobic_training_effect"] == {"mean": 2, "sample_count": 2}
    assert result["days_7"]["daily_moderate_intensity_minutes"]["total"] == 0
    assert result["days_28"]["daily_moderate_intensity_minutes"]["daily_average"] == 20
    assert result["days_7"]["daily_vigorous_intensity_minutes"]["total"] is None
