from pathlib import Path
from unittest.mock import patch

import pytest

from pacebase.adapters.garmin.fit import running_dynamics
from pacebase.domain.errors import SourcePayloadError


def test_session_units_and_missing_values():
    with patch("pacebase.adapters.garmin.fit.Decoder") as decoder:
        decoder.return_value.read.return_value = (
            {"session_mesgs": [{"avg_stance_time": 241.2, "avg_vertical_oscillation": 87.3}]},
            [],
        )
        assert running_dynamics(b"fit") == {
            "avg_ground_contact_time_ms": 241.2,
            "avg_vertical_oscillation_mm": 87.3,
        }
        decoder.return_value.read.return_value = (
            {"session_mesgs": [{"avg_stance_time": 0, "avg_vertical_oscillation": float("nan")}]},
            [],
        )
        assert running_dynamics(b"fit") == {}
        decoder.return_value.read.return_value = ({"session_mesgs": [{}, {}]}, [])
        assert running_dynamics(b"fit") == {}


def test_real_fixture_and_invalid_file():
    fixture = Path(__file__).parents[1] / "fixtures/garmin/synthetic_run.fit"
    assert running_dynamics(fixture.read_bytes()) == {}
    with pytest.raises(SourcePayloadError):
        running_dynamics(b"invalid")


def test_record_average_fallback():
    with patch("pacebase.adapters.garmin.fit.Decoder") as decoder:
        decoder.return_value.read.return_value = (
            {
                "session_mesgs": [{}],
                "record_mesgs": [
                    {"stance_time": 200, "vertical_oscillation": 70},
                    {"stance_time": 240, "vertical_oscillation": 90},
                ],
            },
            [],
        )
        assert running_dynamics(b"fit") == {
            "avg_ground_contact_time_ms": 220.0,
            "avg_vertical_oscillation_mm": 80.0,
        }
