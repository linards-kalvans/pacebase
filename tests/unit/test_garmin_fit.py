import io
import zipfile
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from pacebase.adapters.garmin.fit import decode_run_streams
from pacebase.domain.errors import SourcePayloadError


def test_record_conversion_and_missing_speed():
    records = [
        {"timestamp": datetime(2026, 1, 1), "heart_rate": 140, "speed": 4.0},
        {"timestamp": datetime(2026, 1, 1), "heart_rate": 0, "speed": 0},
    ]
    with patch("pacebase.adapters.garmin.fit.Decoder") as decoder:
        decoder.return_value.read.return_value = ({"record_mesgs": records}, [])
        streams = decode_run_streams(b"fit")
    assert streams.hr == [(datetime(2026, 1, 1, tzinfo=UTC), 140.0)]
    assert streams.pace == [(datetime(2026, 1, 1, tzinfo=UTC), 250.0)]


def test_rejects_bad_archive():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("a.fit", b"a")
        archive.writestr("b.fit", b"b")
    with pytest.raises(SourcePayloadError):
        decode_run_streams(data.getvalue())


def test_rejects_bad_fit():
    with pytest.raises(SourcePayloadError):
        decode_run_streams(b"bad")


@pytest.mark.parametrize("compressed", [False, True])
def test_decode_real_synthetic_fit(compressed):
    from pathlib import Path

    fit = (Path(__file__).parents[1] / "fixtures/garmin/synthetic_run.fit").read_bytes()
    if compressed:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("run.fit", fit)
        fit = output.getvalue()

    streams = decode_run_streams(fit)
    assert [value for _, value in streams.hr] == [140.0, 145.0]
    assert [value for _, value in streams.pace] == [250.0, 500.0]
    assert streams.hr[0][0] == datetime(2026, 1, 1, tzinfo=UTC)
