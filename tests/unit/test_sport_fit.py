from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from pacebase.adapters.garmin.sport_fit import decode_sport_fit
from pacebase.domain.errors import SourcePayloadError

START = datetime(2026, 1, 1, tzinfo=UTC)


def decode(messages, sport):
    with patch("pacebase.adapters.garmin.sport_fit._decode_messages", return_value=messages):
        return decode_sport_fit(b"synthetic", sport)


def test_cycling_preserves_fractional_rpm_and_zero_power_without_running_cadence():
    result = decode(
        {
            "session_mesgs": [{"sport": "cycling"}],
            "record_mesgs": [
                {
                    "timestamp": START,
                    "cadence": 83,
                    "fractional_cadence": 0.5,
                    "power": 0,
                    "position_lat": 123,
                },
                {"timestamp": START + timedelta(seconds=5), "power": 150},
            ],
        },
        "cycling",
    )
    assert result == [
        {
            "kind": "sample",
            "sport": "cycling",
            "timestamp": START.isoformat(),
            "cadence_rpm": 83.5,
            "power_watts": 0,
        },
        {
            "kind": "sample",
            "sport": "cycling",
            "timestamp": (START + timedelta(seconds=5)).isoformat(),
            "power_watts": 150,
        },
    ]


def test_hiking_preserves_elevation_source_and_missing_values():
    result = decode(
        {
            "session_mesgs": [{"sport": "hiking"}],
            "record_mesgs": [
                {"timestamp": START, "enhanced_altitude": 0, "altitude": 20, "distance": 0},
                {"timestamp": START + timedelta(seconds=1), "altitude": 33},
            ],
        },
        "hiking",
    )
    assert result[0]["elevation_m"] == 0
    assert result[0]["elevation_source"] == "enhanced_altitude"
    assert result[1]["elevation_m"] == 33
    assert result[1]["elevation_source"] == "altitude"


def test_strength_keeps_null_repetitions_and_weight_and_rest():
    result = decode(
        {
            "session_mesgs": [{"sport": "training"}],
            "set_mesgs": [
                {
                    "start_time": START,
                    "duration": 45,
                    "repetitions": None,
                    "weight": None,
                    "set_type": "active",
                    "category": [1],
                    "category_subtype": [2],
                },
                {
                    "start_time": START + timedelta(seconds=45),
                    "duration": 60,
                    "set_type": "rest",
                    "repetitions": 0,
                    "weight": 0,
                },
            ],
        },
        "strength",
    )
    assert result[0]["repetitions"] is None and result[0]["weight_kg"] is None
    assert result[0]["category"] == [1] and result[0]["category_subtype"] == [2]
    assert result[1]["set_type"] == "rest" and result[1]["duration_s"] == 60
    assert result[1]["repetitions"] == 0 and result[1]["weight_kg"] == 0


def test_multisport_attributes_only_unambiguous_non_running_samples():
    messages = {
        "session_mesgs": [
            {"sport": "running", "start_time": START, "timestamp": START + timedelta(seconds=10)},
            {
                "sport": "cycling",
                "start_time": START + timedelta(seconds=10),
                "timestamp": START + timedelta(seconds=20),
            },
        ],
        "record_mesgs": [
            {"timestamp": START + timedelta(seconds=1), "cadence": 85},
            {"timestamp": START + timedelta(seconds=10), "cadence": 86},
            {"timestamp": START + timedelta(seconds=11), "cadence": 87},
        ],
    }
    result = decode(messages, "multisport")
    samples = [r for r in result if r["kind"] == "sample"]
    assert len(samples) == 1 and samples[0]["cadence_rpm"] == 87
    assert len([r for r in result if r["kind"] == "session"]) == 2


def test_malformed_and_wrong_sport_rejected():
    with pytest.raises(SourcePayloadError):
        decode(
            {"session_mesgs": [{"sport": "running"}], "record_mesgs": [{"timestamp": START}]},
            "cycling",
        )
    with pytest.raises(SourcePayloadError):
        decode({"record_mesgs": ["broken"]}, "cycling")
    with pytest.raises(SourcePayloadError):
        decode({}, "running")
    with pytest.raises(SourcePayloadError):
        decode({"record_mesgs": []}, "cycling")


def test_sensorless_ride_is_empty_not_zero():
    assert (
        decode(
            {
                "session_mesgs": [{"sport": "cycling"}],
                "record_mesgs": [{"timestamp": START, "heart_rate": 100}],
            },
            "cycling",
        )
        == []
    )
