"""Unit tests for pace/HR efficiency analytics (Task 6).

Covers:
- Filters only runs with positive pace and positive HR
- Least-squares pace/HR slope
- Fewer than 3 qualifying runs → insufficient_data=True, slope=None
- All-null pace or HR runs → excluded
- Non-run activities → excluded
- No diagnosis, risk scores, prescriptions
"""

from datetime import UTC, datetime

from pacebase.analytics.efficiency import (  # type: ignore[import-untyped]
    calculate_efficiency,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(**kwargs: object) -> dict[str, object]:
    """Return a run activity dict."""
    defaults: dict[str, object] = {
        "activity_type": "run",
        "start_time": datetime(2026, 8, 11, 8, 0, 0, tzinfo=UTC),
        "distance": 10000.0,
        "duration": 3600,
        "average_hr": 150,
        "average_pace": 360.0,  # 6:00 min/km
    }
    defaults.update(kwargs)
    return defaults


# ---------------------------------------------------------------------------
# Basic efficiency calculation
# ---------------------------------------------------------------------------


def test_efficiency_uses_only_runs_with_positive_pace_and_hr() -> None:
    """Only runs with both positive pace and HR are qualifying."""
    activities = [
        _run(average_pace=300.0, average_hr=140),  # qualifying
        _run(average_hr=None),  # no HR → excluded
        _run(average_pace=None),  # no pace → excluded
        _run(average_pace=0.0, average_hr=140),  # zero pace → excluded
        _run(average_pace=300.0, average_hr=0),  # zero HR → excluded
    ]
    result = calculate_efficiency(activities)
    assert result.qualifying_runs == 1


def test_efficiency_excludes_non_runs() -> None:
    """Ride, swim, walk etc. are not included in efficiency."""
    activities = [
        _run(average_pace=300.0, average_hr=140),
        {
            "activity_type": "ride",
            "average_pace": None,
            "average_hr": 135,
            "start_time": datetime(2026, 8, 11, 8, 0, 0, tzinfo=UTC),
            "distance": 40000.0,
            "duration": 5400,
        },
    ]
    result = calculate_efficiency(activities)
    assert result.qualifying_runs == 1


def test_efficiency_calculates_least_squares_slope() -> None:
    """With 3+ qualifying runs, efficiency returns a slope."""
    activities = [
        _run(average_pace=300.0, average_hr=140),
        _run(average_pace=330.0, average_hr=148),
        _run(average_pace=360.0, average_hr=155),
    ]
    result = calculate_efficiency(activities)
    assert result.qualifying_runs == 3
    assert result.slope is not None
    # Higher HR correlates with slower pace → positive slope
    assert result.slope > 0


# ---------------------------------------------------------------------------
# Insufficient data
# ---------------------------------------------------------------------------


def test_efficiency_fewer_than_three_qualifying_returns_insufficient_data() -> None:
    """Fewer than 3 qualifying runs → insufficient_data=True, slope=None."""
    activities = [
        _run(average_pace=300.0, average_hr=140),
        _run(average_pace=330.0, average_hr=148),
    ]
    result = calculate_efficiency(activities)
    assert result.qualifying_runs == 2
    assert result.insufficient_data is True
    assert result.slope is None


def test_efficiency_zero_qualifying_runs() -> None:
    """No qualifying runs → insufficient_data=True."""
    activities = [
        _run(average_pace=None, average_hr=140),
        _run(average_hr=None, average_pace=300.0),
    ]
    result = calculate_efficiency(activities)
    assert result.qualifying_runs == 0
    assert result.insufficient_data is True
    assert result.slope is None


def test_efficiency_empty_activity_list() -> None:
    """Empty activities → insufficient_data=True."""
    result = calculate_efficiency([])
    assert result.qualifying_runs == 0
    assert result.insufficient_data is True


# ---------------------------------------------------------------------------
# Result structure
# ---------------------------------------------------------------------------


def test_efficiency_result_exposes_method() -> None:
    """EfficiencyResult must expose the calculation method."""
    result = calculate_efficiency([])
    assert result.method is not None


def test_efficiency_result_has_schema_version() -> None:
    """EfficiencyResult must include schema_version."""
    result = calculate_efficiency([])
    assert result.schema_version == "1.0"


EFFICIENCY_APPROVED_KEYS = {
    "schema_version",
    "method",
    "insufficient_data",
    "qualifying_runs",
    "slope",
    "intercept",
}

EFFICIENCY_PROHIBITED_KEYS = {
    "recommendation",
    "diagnosis",
    "risk_score",
    "prescription",
    "advice",
}


def test_efficiency_result_fields_equal_approved_public_keys() -> None:
    """EfficiencyResult dataclass fields must match approved public response keys."""
    result = calculate_efficiency([])
    actual = set(result.__dataclass_fields__.keys())
    assert actual <= EFFICIENCY_APPROVED_KEYS, (
        f"Unexpected fields: {actual - EFFICIENCY_APPROVED_KEYS}"
    )
    assert actual.isdisjoint(EFFICIENCY_PROHIBITED_KEYS), (
        f"Forbidden fields present: {actual & EFFICIENCY_PROHIBITED_KEYS}"
    )


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_efficiency_all_runs_same_pace_hr() -> None:
    """When all runs have identical pace/HR, slope should be ~0."""
    activities = [
        _run(average_pace=300.0, average_hr=150),
        _run(average_pace=300.0, average_hr=150),
        _run(average_pace=300.0, average_hr=150),
    ]
    result = calculate_efficiency(activities)
    assert result.qualifying_runs == 3
    assert result.slope is not None
    assert abs(result.slope) < 0.01


def test_efficiency_constant_hr_preserves_legacy_fallback() -> None:
    """Constant HR cannot identify a slope; retain the legacy fallback."""
    result = calculate_efficiency(
        [
            _run(average_pace=300.0, average_hr=150),
            _run(average_pace=330.0, average_hr=150),
            _run(average_pace=390.0, average_hr=150),
        ]
    )
    assert result.qualifying_runs == 3
    assert result.insufficient_data is False
    assert result.slope == 0.0
    assert result.intercept == 340.0


def test_efficiency_negative_correlation() -> None:
    """Higher HR with faster pace (negative slope) should be calculated."""
    activities = [
        _run(average_pace=360.0, average_hr=140),  # slow pace, low HR
        _run(average_pace=330.0, average_hr=150),
        _run(average_pace=300.0, average_hr=160),  # fast pace, high HR
    ]
    result = calculate_efficiency(activities)
    assert result.qualifying_runs == 3
    assert result.slope is not None
    assert result.slope < 0  # faster pace = lower pace value
