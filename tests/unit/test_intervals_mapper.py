"""Unit tests for Intervals provider → domain mapper (Task 4).

Covers:
- Activity mapping: run, ride, missing fields
- Only run activities get flagged as runs
- Absent provider metrics become None
- Wellness record mapping
- Run stream mapping
- SourcePayloadError for malformed payload/time/numeric values
"""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from pacebase.adapters.intervals.mapper import (  # type: ignore[import-untyped]
    map_activity,
    map_run_streams,
    map_wellness,
)
from pacebase.domain.errors import SourcePayloadError  # type: ignore[import-untyped]

# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

FIXTURE_DIR = Path(__file__).parent.parent / "fixtures" / "intervals"


def _load_json(name: str) -> list[dict] | dict:
    path = FIXTURE_DIR / name
    if not path.exists():
        # Fallback for cases where fixtures are read from a different CWD
        alt = Path.cwd() / "tests" / "fixtures" / "intervals" / name
        if alt.exists():
            path = alt
    return json.loads(path.read_text())


# ---------------------------------------------------------------------------
# Activity mapping
# ---------------------------------------------------------------------------


def test_map_activity_converts_intervals_run() -> None:
    """Running activity is mapped with run type and all available fields."""
    payload = _load_json("activities.json")[0]
    activity = map_activity(payload, source="intervals")

    assert activity.external_id == "i1"
    assert activity.source == "intervals"
    assert activity.activity_type == "run"
    assert activity.start_time == datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC)
    assert activity.duration == 3600
    assert activity.distance == 10000.0
    assert activity.elevation_gain == 50.0
    assert activity.average_hr == 155
    assert activity.max_hr == 180
    assert activity.training_load == 85.5
    assert activity.perceived_effort == 6
    assert activity.average_speed == 2.82


def test_map_activity_converts_ride() -> None:
    """Ride activity is mapped with ride type."""
    payload = _load_json("activities.json")[1]
    activity = map_activity(payload, source="intervals")

    assert activity.external_id == "i2"
    assert activity.activity_type == "ride"
    assert activity.distance == 40000.0


def test_map_activity_preserves_absent_fields_as_none() -> None:
    """Missing optional provider metrics must be None, never defaulted."""
    payload = _load_json("activities.json")[2]
    activity = map_activity(payload, source="intervals")

    assert activity.average_hr is None
    assert activity.max_hr is None
    assert activity.external_id == "i3"
    assert activity.activity_type == "run"


def test_map_activity_with_null_source_updated_at() -> None:
    """Activity with no source_updated_at field works."""
    payload = {
        "id": "x1",
        "type": "Run",
        "start_date_local": "2026-08-11T06:00:00",
        "elapsed_time": 1800,
        "distance": 5000,
        "has_heartrate": False,
        "is_run": True,
    }
    activity = map_activity(payload, source="intervals")
    assert activity.source_updated_at is None


def test_map_activity_source_updated_at_when_present() -> None:
    """source_updated_at from provider is captured and timezone-aware."""
    payload = {
        "id": "x1",
        "type": "Run",
        "start_date_local": "2026-08-11T06:00:00",
        "elapsed_time": 1800,
        "distance": 5000,
        "has_heartrate": False,
        "is_run": True,
        "updated": "2026-08-11T14:30:00+00:00",
    }
    activity = map_activity(payload, source="intervals")
    assert activity.source_updated_at is not None
    assert activity.source_updated_at.tzinfo is not None  # type: ignore[union-attr]


def test_map_activity_without_distance_and_duration() -> None:
    """Activity with entirely missing numeric fields maps cleanly."""
    payload = {
        "id": "x1",
        "type": "Walk",
        "start_date_local": "2026-08-11T06:00:00",
        "elapsed_time": 0,
        "has_heartrate": False,
        "is_run": False,
    }
    activity = map_activity(payload, source="intervals")
    assert activity.activity_type == "walk"
    assert activity.distance is None


def test_map_activity_missing_type_maps_to_unknown() -> None:
    """Missing 'type' maps to the safe raw representation 'unknown', not 'run'."""
    payload = {"id": "x-unknown", "start_date_local": "2026-08-11T06:00:00"}
    activity = map_activity(payload, source="intervals")
    assert activity.activity_type == "unknown"


def test_map_activity_missing_type_derived_category_is_other() -> None:
    """The raw 'unknown' type derives the 'other' category."""
    from pacebase.domain.activity_categories import category_for_activity_type

    payload = {"id": "x-unknown", "start_date_local": "2026-08-11T06:00:00"}
    activity = map_activity(payload, source="intervals")
    assert category_for_activity_type(activity.activity_type) == "other"


# ---------------------------------------------------------------------------
# Malformed payloads → SourcePayloadError
# ---------------------------------------------------------------------------


def test_map_activity_missing_id_raises_source_payload_error() -> None:
    """Missing external ID must raise SourcePayloadError with external_id context."""
    with pytest.raises(SourcePayloadError) as exc_info:
        map_activity({"type": "Run", "start_date_local": "2026-08-11T06:00:00"}, source="intervals")
    assert "id" in str(exc_info.value).lower()


def test_map_activity_malformed_timestamp_raises_source_payload_error() -> None:
    """Unparseable timestamp must raise SourcePayloadError tied to external_id."""
    payload = {"id": "bad-ts", "type": "Run", "start_date_local": "not-a-date"}
    with pytest.raises(SourcePayloadError) as exc_info:
        map_activity(payload, source="intervals")
    assert exc_info.value.external_id == "bad-ts"  # type: ignore[attr-defined]


def test_map_activity_non_numeric_field_raises_source_payload_error() -> None:
    """Non-numeric duration/distance must raise SourcePayloadError."""
    payload = {
        "id": "bad-num",
        "type": "Run",
        "start_date_local": "2026-08-11T06:00:00",
        "elapsed_time": "abc",
    }
    with pytest.raises(SourcePayloadError) as exc_info:
        map_activity(payload, source="intervals")
    assert exc_info.value.external_id == "bad-num"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Wellness mapping
# ---------------------------------------------------------------------------


def test_map_wellness_converts_all_fields() -> None:
    """Wellness payload with all fields maps correctly."""
    payload = _load_json("wellness.json")[0]
    wellness = map_wellness(payload, source="intervals")

    assert wellness.date == date(2026, 8, 11)
    assert wellness.resting_hr == 52
    assert wellness.hrv == 78
    assert wellness.hrv_type is None  # unlabeled provider value stays unknown
    assert wellness.sleep_duration == 7.5  # 27000s ÷ 3600
    assert wellness.sleep_score == 85.0
    assert wellness.stress == 22.0
    assert wellness.weight == 72.5
    assert wellness.vo2max == 55.0


def test_map_wellness_all_null_fields() -> None:
    """Wellness with all null metrics must map them as None."""
    payload = json.loads(FIXTURE_DIR.joinpath("missing_wellness.json").read_text())
    wellness = map_wellness(payload, source="intervals")

    assert wellness.resting_hr is None
    assert wellness.hrv is None
    assert wellness.sleep_duration is None
    assert wellness.sleep_score is None
    assert wellness.weight is None
    assert wellness.vo2max is None


def test_map_wellness_preserves_explicit_sdnn_provenance() -> None:
    """An explicit ``hrv_sdnn`` field records a known SDNN measurement type."""
    payload = {
        "id": "2026-08-11",
        "calendar_date": "2026-08-11",
        "hrv_sdnn": 64,
    }

    wellness = map_wellness(payload, source="intervals")

    assert wellness.hrv == 64
    assert wellness.hrv_type == "sdnn"


def test_map_wellness_explicit_sdnn_wins_without_truthiness_fallback() -> None:
    """Explicit SDNN is preferred and a zero is still a reported value."""
    payload = {
        "id": "2026-08-11",
        "calendar_date": "2026-08-11",
        "hrv": 90,
        "hrv_sdnn": 0,
    }

    wellness = map_wellness(payload, source="intervals")

    assert wellness.hrv == 0
    assert wellness.hrv_type == "sdnn"


def test_map_wellness_current_api_camel_case_sdnn_provenance() -> None:
    """The current Wellness API field ``hrvSDNN`` records a known SDNN type."""
    payload = {
        "id": "2026-08-11",
        "restingHR": 52,
        "hrv": 78,
        "hrvSDNN": 64,
        "sleepSecs": 27000,
    }

    wellness = map_wellness(payload, source="intervals")

    assert wellness.hrv == 64
    assert wellness.hrv_type == "sdnn"
    assert wellness.resting_hr == 52
    assert wellness.sleep_duration == 7.5


def test_map_wellness_camel_case_sdnn_zero_is_preserved() -> None:
    """An explicit zero ``hrvSDNN`` is still a reported SDNN measurement."""
    payload = {
        "id": "2026-08-11",
        "hrv": 90,
        "hrvSDNN": 0,
    }

    wellness = map_wellness(payload, source="intervals")

    assert wellness.hrv == 0
    assert wellness.hrv_type == "sdnn"


def test_map_wellness_camel_case_sdnn_null_falls_back_to_unlabeled_hrv() -> None:
    """A null ``hrvSDNN`` must not claim a type for the generic ``hrv`` value."""
    payload = {
        "id": "2026-08-11",
        "hrv": 90,
        "hrvSDNN": None,
    }

    wellness = map_wellness(payload, source="intervals")

    assert wellness.hrv == 90
    assert wellness.hrv_type is None


def test_map_wellness_current_api_sdnn_alias_wins_over_legacy_alias() -> None:
    """Current camelCase ``hrvSDNN`` takes precedence over legacy ``hrv_sdnn``."""
    payload = {
        "id": "2026-08-11",
        "hrvSDNN": 64,
        "hrv_sdnn": 70,
    }

    wellness = map_wellness(payload, source="intervals")

    assert wellness.hrv == 64
    assert wellness.hrv_type == "sdnn"


def test_map_wellness_null_camel_sdnn_falls_back_to_legacy_alias() -> None:
    """A null camelCase alias falls back to the legacy alias, not generic ``hrv``."""
    payload = {
        "id": "2026-08-11",
        "hrv": 90,
        "hrvSDNN": None,
        "hrv_sdnn": 70,
    }

    wellness = map_wellness(payload, source="intervals")

    assert wellness.hrv == 70
    assert wellness.hrv_type == "sdnn"


def test_map_wellness_blank_camel_sdnn_falls_back_to_legacy_alias() -> None:
    """A blank camelCase alias is absent; a valid legacy alias keeps SDNN provenance."""
    payload = {
        "id": "2026-08-11",
        "hrv": 90,
        "hrvSDNN": "",
        "hrv_sdnn": 70,
    }

    wellness = map_wellness(payload, source="intervals")

    assert wellness.hrv == 70
    assert wellness.hrv_type == "sdnn"


def test_map_wellness_malformed_camel_sdnn_raises_without_silent_fallback() -> None:
    """Malformed numeric aliases stay errors; never borrow a type from another value."""
    payload = {
        "id": "2026-08-11",
        "hrv": 90,
        "hrvSDNN": "not-a-number",
        "hrv_sdnn": 70,
    }

    with pytest.raises(SourcePayloadError) as exc_info:
        map_wellness(payload, source="intervals")

    assert exc_info.value.external_id == "2026-08-11"  # type: ignore[attr-defined]


def test_map_wellness_null_sdnn_aliases_keep_generic_hrv_untyped() -> None:
    """Null provenance on both aliases must not type the generic ``hrv`` value."""
    payload = {
        "id": "2026-08-11",
        "hrv": 90,
        "hrvSDNN": None,
        "hrv_sdnn": None,
    }

    wellness = map_wellness(payload, source="intervals")

    assert wellness.hrv == 90
    assert wellness.hrv_type is None


def test_map_wellness_unlabeled_zero_hrv_is_not_treated_as_missing() -> None:
    payload = {
        "id": "2026-08-11",
        "calendar_date": "2026-08-11",
        "hrv": 0,
    }

    wellness = map_wellness(payload, source="intervals")

    assert wellness.hrv == 0
    assert wellness.hrv_type is None


def test_map_wellness_generic_hrv_type_labels_untyped_value() -> None:
    """Configured generic type labels a present untyped provider value."""
    payload = {
        "id": "2026-08-11",
        "hrv": 78,
    }

    wellness = map_wellness(payload, source="intervals", generic_hrv_type="rmssd")

    assert wellness.hrv == 78
    assert wellness.hrv_type == "rmssd"


def test_map_wellness_generic_hrv_type_labels_zero_value() -> None:
    """A reported zero generic value is still labelled; zero is not absent."""
    payload = {
        "id": "2026-08-11",
        "hrv": 0,
    }

    wellness = map_wellness(payload, source="intervals", generic_hrv_type="sdnn")

    assert wellness.hrv == 0
    assert wellness.hrv_type == "sdnn"


def test_map_wellness_explicit_sdnn_wins_over_generic_hrv_type() -> None:
    """Explicit SDNN provenance takes precedence over the configured generic type."""
    payload = {
        "id": "2026-08-11",
        "hrv": 90,
        "hrvSDNN": 64,
    }

    wellness = map_wellness(payload, source="intervals", generic_hrv_type="rmssd")

    assert wellness.hrv == 64
    assert wellness.hrv_type == "sdnn"


def test_map_wellness_generic_hrv_type_not_applied_when_hrv_absent() -> None:
    """Configured type must not label a missing generic value."""
    payload = {
        "id": "2026-08-11",
    }

    wellness = map_wellness(payload, source="intervals", generic_hrv_type="sdnn")

    assert wellness.hrv is None
    assert wellness.hrv_type is None


def test_map_wellness_generic_hrv_type_applies_when_sdnn_is_null() -> None:
    """A null SDNN alias is not an explicit claim; generic type still applies."""
    payload = {
        "id": "2026-08-11",
        "hrv": 90,
        "hrvSDNN": None,
    }

    wellness = map_wellness(payload, source="intervals", generic_hrv_type="rmssd")

    assert wellness.hrv == 90
    assert wellness.hrv_type == "rmssd"


def test_map_wellness_malformed_sdnn_still_raises_with_generic_type() -> None:
    """Malformed explicit SDNN stays an error; generic type is not a fallback."""
    payload = {
        "id": "2026-08-11",
        "hrv": 90,
        "hrvSDNN": "not-a-number",
    }

    with pytest.raises(SourcePayloadError) as exc_info:
        map_wellness(payload, source="intervals", generic_hrv_type="rmssd")

    assert exc_info.value.external_id == "2026-08-11"  # type: ignore[attr-defined]


def test_map_wellness_malformed_generic_hrv_still_raises_with_type_configured() -> None:
    """A malformed generic value stays an error even when a type is configured."""
    payload = {
        "id": "2026-08-11",
        "hrv": "not-a-number",
    }

    with pytest.raises(SourcePayloadError) as exc_info:
        map_wellness(payload, source="intervals", generic_hrv_type="sdnn")

    assert exc_info.value.external_id == "2026-08-11"  # type: ignore[attr-defined]


def test_map_wellness_missing_calendar_date_raises_source_payload_error() -> None:
    """Missing calendar_date must raise SourcePayloadError."""
    with pytest.raises(SourcePayloadError):
        map_wellness({"id": "w1", "resting_hr": 52}, source="intervals")


def test_map_wellness_malformed_date_raises_source_payload_error() -> None:
    """Unparseable calendar_date must raise SourcePayloadError."""
    payload = {"id": "w1", "calendar_date": "garbage"}
    with pytest.raises(SourcePayloadError) as exc_info:
        map_wellness(payload, source="intervals")
    assert "garbage" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Timezone boundary
# ---------------------------------------------------------------------------


def test_map_activity_timezone_boundary_preserves_source_offset() -> None:
    """Activity crossing timezone boundary preserves the original offset."""
    payload = json.loads(FIXTURE_DIR.joinpath("timezone_boundary.json").read_text())
    activity = map_activity(payload, source="intervals")
    # 2026-08-10T23:30:00-04:00 → 2026-08-11T03:30:00 UTC
    assert activity.start_time.hour == 3
    assert activity.start_time.utcoffset() is not None


# ---------------------------------------------------------------------------
# Run stream mapping
# ---------------------------------------------------------------------------


def test_map_run_streams_extracts_hr_and_pace_samples() -> None:
    """Run stream payload yields (timestamp, value) tuples for hr and pace."""
    payload = json.loads(FIXTURE_DIR.joinpath("run_streams.json").read_text())
    streams = map_run_streams(payload, start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC))

    assert streams is not None
    assert len(streams.hr) == 6
    assert len(streams.pace) == 6
    assert streams.hr[0] == (datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), 135.0)
    # pace = 1000 / velocity_smooth → 1000 / 3.0 = 333.33
    assert abs(streams.pace[0][1] - 333.33) < 1.0


def test_map_run_streams_with_missing_hr_field() -> None:
    """Streams missing heartrate data must raise SourcePayloadError."""
    payload = {"id": "i1", "streams": {"time": [0], "velocity_smooth": [3.0]}}
    with pytest.raises(SourcePayloadError):
        map_run_streams(payload, start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC))


def test_map_run_streams_with_missing_velocity_field() -> None:
    """Streams missing velocity/pace data must raise SourcePayloadError."""
    payload = {"id": "i1", "streams": {"time": [0], "heartrate": [140]}}
    with pytest.raises(SourcePayloadError):
        map_run_streams(payload, start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC))


def test_map_run_streams_malformed_time_value_raises_source_payload_error() -> None:
    """Non-numeric time must raise SourcePayloadError."""
    payload = {
        "id": "i1",
        "streams": {"time": ["bad"], "heartrate": [140], "velocity_smooth": [3.0]},
    }
    with pytest.raises(SourcePayloadError) as exc_info:
        map_run_streams(payload, start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC))
    assert exc_info.value.external_id == "i1"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Revised activity (idempotency)
# ---------------------------------------------------------------------------


def test_map_revised_activity_shows_updated_values() -> None:
    """Revised activity JSON maps with changed distance/duration."""
    payload = json.loads(FIXTURE_DIR.joinpath("revised_activity.json").read_text())
    activity = map_activity(payload, source="intervals")

    assert activity.external_id == "i1"
    assert activity.distance == 10500.0
    assert activity.duration == 3700
    assert activity.average_hr == 152


# ---------------------------------------------------------------------------
# Velocity → pace: zero/negative → absent, positive → 1000/v
# ---------------------------------------------------------------------------


def test_map_run_streams_zero_or_negative_velocity_produces_no_pace() -> None:
    """Zero or negative velocity must yield absent pace samples, never 0.0.

    Also validates: positive velocity maps to 1000 / velocity.
    """
    payload = {
        "id": "i-vel",
        "streams": {
            "time": [0, 60, 120],
            "heartrate": [140, 145, 150],
            "velocity_smooth": [0.0, 4.0, -2.0],
        },
    }
    streams = map_run_streams(payload, start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC))
    assert streams is not None

    # velocity 0.0 → pace absent (excluded from pace list)
    # velocity 4.0 → pace ≈ 1000 / 4.0 = 250.0
    # velocity -2.0 → pace absent
    assert len(streams.pace) == 1, (
        f"Expected 1 pace sample from velocity [0, 4, -2], got {len(streams.pace)}"
    )
    assert abs(streams.pace[0][1] - 250.0) < 0.1


# ---------------------------------------------------------------------------
# icu_training_load field alias
# ---------------------------------------------------------------------------


def _activity_payload(**overrides: object) -> dict:
    base: dict = {
        "id": "tl-1",
        "type": "Run",
        "start_date_local": "2026-08-11T06:00:00",
        "elapsed_time": 3600,
        "distance": 10000,
    }
    base.update(overrides)
    return base


def test_map_activity_maps_icu_training_load() -> None:
    """Current provider field icu_training_load maps to training_load."""
    activity = map_activity(_activity_payload(icu_training_load=85.5), source="intervals")
    assert activity.training_load == 85.5


def test_map_activity_icu_training_load_takes_precedence() -> None:
    """When both aliases exist, icu_training_load wins over legacy training_load."""
    activity = map_activity(
        _activity_payload(icu_training_load=99.9, training_load=11.1),
        source="intervals",
    )
    assert activity.training_load == 99.9


def test_map_activity_icu_training_load_zero_preserved() -> None:
    """Zero icu_training_load must be preserved, never fall back to legacy."""
    activity = map_activity(
        _activity_payload(icu_training_load=0, training_load=50),
        source="intervals",
    )
    assert activity.training_load == 0


def test_map_activity_icu_training_load_explicit_none_not_fallback() -> None:
    """Explicit None icu_training_load stays None, must not fall back to legacy."""
    activity = map_activity(
        _activity_payload(icu_training_load=None, training_load=50),
        source="intervals",
    )
    assert activity.training_load is None


def test_map_activity_missing_both_aliases_is_none() -> None:
    """Neither alias present → training_load stays None."""
    activity = map_activity(_activity_payload(), source="intervals")
    assert activity.training_load is None


def test_map_activity_legacy_training_load_fallback() -> None:
    """Legacy training_load still maps when icu_training_load is absent."""
    activity = map_activity(_activity_payload(training_load=45.0), source="intervals")
    assert activity.training_load == 45.0
