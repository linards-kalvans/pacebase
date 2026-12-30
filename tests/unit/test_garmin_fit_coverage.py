from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from pacebase.adapters.garmin.fit import decode_run_streams


def test_irregular_records_laps_and_timer_events():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    records = [
        {"timestamp": start, "distance": 0, "enhanced_altitude": 100, "speed": 0},
        {
            "timestamp": start + timedelta(seconds=17),
            "distance": 30,
            "altitude": 110,
            "speed": 3,
            "heart_rate": 130,
            "power": 250,
            "temperature": 3,
            "cadence": 82,
            "fractional_cadence": 0.25,
        },
        {"timestamp": start + timedelta(seconds=70), "distance": 35, "altitude": 105},
    ]
    laps = [
        {
            "start_time": start,
            "timestamp": start + timedelta(seconds=70),
            "total_elapsed_time": 70,
            "total_timer_time": 30,
            "total_distance": 35,
            "lap_trigger": "manual",
            "wkt_step_index": 2,
            "intensity": "active",
        }
    ]
    events = [
        {"timestamp": start + timedelta(seconds=20), "event": "timer", "event_type": "stop"},
        {"timestamp": start + timedelta(seconds=60), "event": "timer", "event_type": "start"},
    ]
    with patch(
        "pacebase.adapters.garmin.fit._decode_messages",
        return_value={
            "record_mesgs": records,
            "lap_mesgs": laps,
            "event_mesgs": events,
        },
    ):
        streams = decode_run_streams(b"fit")
    assert len(streams.fit_samples) == 3
    assert streams.fit_samples[0]["speed"] == 0
    assert streams.fit_samples[0]["altitude_source"] == "enhanced_altitude"
    assert streams.fit_samples[1]["altitude_source"] == "altitude"
    assert streams.fit_samples[1]["cadence_spm"] == 164.5
    assert len(streams.pace) == 1
    assert streams.fit_laps[0]["wkt_step_index"] == 2
    assert streams.fit_laps[0]["total_timer_time"] == 30
    assert len(streams.fit_events) == 2
