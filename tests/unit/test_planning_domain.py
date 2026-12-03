"""Domain value-object behaviour for the planning feature.

Approved model:
- Goal: event (identity, e.g. 'UTMB'), target_date, distance_m, ascent_m,
  status (active/completed/archived), optional gpx_xml, deleted_at (soft delete).
  No name/title fields.
- TrainingPlan: title, optional description, Monday-start weeks, goal_ids.
  Hard delete only — no deleted_at.
- SubjectiveFeeling: timestamp, scores 1..5, optional note. Hard delete only.

Covers:
- PlanWeek week_start must fall on Monday
- PlanTarget kind must be one of long_run, speed, strength
- PlanTarget rejects negative distance/duration/ascent
- Goal status restricted to active, completed, archived
- SubjectiveFeeling scores must be integers in 1..5
- TrainingPlan rejects duplicate Monday week_start entries
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from pacebase.domain.entities import (  # type: ignore[import-not-found]
    Goal,
    PlanTarget,
    PlanWeek,
    SubjectiveFeeling,
    TrainingPlan,
)

# ---------------------------------------------------------------------------
# PlanWeek — Monday anchor
# ---------------------------------------------------------------------------


def test_plan_week_accepts_monday() -> None:
    """2026-08-10 is Monday; construction succeeds."""
    monday = date(2026, 8, 10)
    week = PlanWeek(week_start=monday, outline=None, targets=[])
    assert week.week_start == monday


@pytest.mark.parametrize("bad_date", [date(2026, 8, 11), date(2026, 8, 12), date(2026, 8, 16)])
def test_plan_week_rejects_non_monday(bad_date: date) -> None:
    """Non-Monday week_start raises ValueError."""
    with pytest.raises(ValueError):
        PlanWeek(week_start=bad_date, outline=None, targets=[])


# ---------------------------------------------------------------------------
# PlanTarget — kind and measurement constraints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["long_run", "speed", "strength"])
def test_plan_target_accepts_valid_kind(kind: str) -> None:
    """Valid target kinds construct without error."""
    target = PlanTarget(
        kind=kind, distance_m=10000.0, duration_s=3600, ascent_m=100.0, description=None
    )
    assert target.kind == kind


@pytest.mark.parametrize("bad_kind", ["easy_run", "tempo", "LONG_RUN", ""])
def test_plan_target_rejects_unknown_kind(bad_kind: str) -> None:
    """Unknown kind raises ValueError."""
    with pytest.raises(ValueError):
        PlanTarget(kind=bad_kind, distance_m=None, duration_s=None, ascent_m=None, description=None)


def test_plan_target_rejects_negative_distance() -> None:
    """Negative distance_m is invalid."""
    with pytest.raises(ValueError):
        PlanTarget(
            kind="long_run",
            distance_m=-1.0,
            duration_s=None,
            ascent_m=None,
            description=None,
        )


def test_plan_target_rejects_zero_duration() -> None:
    """Duration must be positive when supplied; zero is invalid."""
    with pytest.raises(ValueError):
        PlanTarget(
            kind="speed",
            distance_m=None,
            duration_s=0,
            ascent_m=None,
            description=None,
        )


def test_plan_target_rejects_negative_duration() -> None:
    """Negative duration is invalid."""
    with pytest.raises(ValueError):
        PlanTarget(
            kind="speed",
            distance_m=None,
            duration_s=-60,
            ascent_m=None,
            description=None,
        )


def test_plan_target_rejects_negative_ascent() -> None:
    """Negative ascent_m is invalid."""
    with pytest.raises(ValueError):
        PlanTarget(
            kind="long_run",
            distance_m=None,
            duration_s=None,
            ascent_m=-5.0,
            description=None,
        )


def test_plan_target_accepts_zero_distance_and_ascent() -> None:
    """Zero distance and zero ascent are valid non-negative values."""
    target = PlanTarget(
        kind="strength",
        distance_m=0.0,
        duration_s=60,
        ascent_m=0.0,
        description=None,
    )
    assert target.distance_m == 0.0
    assert target.ascent_m == 0.0


# ---------------------------------------------------------------------------
# Goal — status and event identity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["active", "completed", "archived", "draft", "cancelled"])
def test_goal_accepts_valid_status(status: str) -> None:
    """Valid goal status values construct without error.

    event is the identity (e.g. 'UTMB'), not a sport type.
    """
    goal = Goal(
        id=1,
        event="UTMB",
        target_date=date(2027, 8, 1),
        distance_m=170000.0,
        ascent_m=10000.0,
        status=status,
        gpx_xml=None,
    )
    assert goal.status == status
    assert goal.event == "UTMB"


@pytest.mark.parametrize("bad_status", ["planned", "ACTIVE", ""])
def test_goal_rejects_invalid_status(bad_status: str) -> None:
    """Invalid status raises ValueError."""
    with pytest.raises(ValueError):
        Goal(
            id=1,
            event="UTMB",
            target_date=date(2027, 8, 1),
            distance_m=170000.0,
            ascent_m=10000.0,
            status=bad_status,
            gpx_xml=None,
        )


def test_goal_rejects_negative_distance_m() -> None:
    """Negative distance_m is invalid (missing metrics stay None, never negative)."""
    with pytest.raises(ValueError):
        Goal(
            id=1,
            event="UTMB",
            target_date=date(2027, 8, 1),
            distance_m=-1.0,
            ascent_m=10000.0,
            status="active",
            gpx_xml=None,
        )


def test_goal_rejects_negative_ascent_m() -> None:
    """Negative ascent_m is invalid (missing metrics stay None, never negative)."""
    with pytest.raises(ValueError):
        Goal(
            id=1,
            event="UTMB",
            target_date=date(2027, 8, 1),
            distance_m=170000.0,
            ascent_m=-1.0,
            status="active",
            gpx_xml=None,
        )


def test_goal_rejects_datetime_as_typed_date() -> None:
    """Typed dates must be calendar dates, not datetimes."""
    with pytest.raises(ValueError, match="target_date must be a date"):
        Goal(
            event="UTMB",
            target_date=datetime(2027, 8, 1, tzinfo=UTC),
            goal_type="race",
        )


def test_goal_rejects_target_date_before_effective_start() -> None:
    """An effective period cannot start after the goal deadline."""
    with pytest.raises(ValueError, match="on or after effective_start"):
        Goal(
            event="Weekly volume",
            goal_type="volume",
            distance_m=35000.0,
            category="running",
            effective_start=date(2026, 9, 1),
            target_date=date(2026, 8, 31),
            metric="run_distance",
            unit="m",
            period="calendar_week",
            target_min=35000.0,
        )


def test_count_metric_targets_must_be_whole_numbers() -> None:
    """Count targets reject fractional sessions while allowing integral floats."""
    with pytest.raises(ValueError, match="whole number"):
        Goal(
            event="Strength consistency",
            goal_type="consistency",
            metric="strength_session_count",
            unit="count",
            period="calendar_week",
            target_min=2.5,
        )

    goal = Goal(
        event="Strength consistency",
        goal_type="consistency",
        metric="strength_session_count",
        unit="count",
        period="calendar_week",
        target_min=3.0,
    )
    assert goal.target_min == 3.0


def test_goal_allows_blank_optional_text_for_legacy_rows() -> None:
    """Rows persisted before non-blank validation must still load."""
    goal = Goal(
        event="Legacy race",
        target_date=date(2027, 8, 1),
        notes="",
        terrain="",
        completion_objective="",
        event_url="",
    )
    assert goal.notes == ""
    assert goal.terrain == ""


# ---------------------------------------------------------------------------
# SubjectiveFeeling — score ranges
# ---------------------------------------------------------------------------


def test_feeling_accepts_in_range_scores() -> None:
    """Scores 1..5 inclusive construct without error."""
    feeling = SubjectiveFeeling(
        id=1,
        timestamp=datetime(2026, 8, 11, 20, 0, tzinfo=UTC),
        energy=3,
        sleep_quality=4,
        soreness=2,
        stress=5,
        motivation=1,
        note=None,
    )
    assert feeling.energy == 3


@pytest.mark.parametrize(
    "field, bad_value",
    [
        ("energy", 0),
        ("energy", 6),
        ("sleep_quality", -1),
        ("soreness", 10),
        ("stress", 0),
        ("motivation", 6),
    ],
)
def test_feeling_rejects_out_of_range_scores(field: str, bad_value: int) -> None:
    """Out-of-range score raises ValueError."""
    base = {
        "id": 1,
        "timestamp": datetime(2026, 8, 11, 20, 0, tzinfo=UTC),
        "energy": 3,
        "sleep_quality": 3,
        "soreness": 3,
        "stress": 3,
        "motivation": 3,
        "note": None,
    }
    base[field] = bad_value
    with pytest.raises(ValueError):
        SubjectiveFeeling(**base)


def test_feeling_accepts_single_rating_with_unknowns() -> None:
    """Partial feedback keeps omitted ratings as None, never 3."""
    feeling = SubjectiveFeeling(
        id=1,
        timestamp=datetime(2026, 8, 11, 20, 0, tzinfo=UTC),
        energy=4,
    )
    assert feeling.energy == 4
    assert feeling.sleep_quality is None
    assert feeling.soreness is None
    assert feeling.stress is None
    assert feeling.motivation is None


def test_feeling_accepts_note_only() -> None:
    """A non-blank note is a real observation without numeric scores."""
    feeling = SubjectiveFeeling(
        id=1,
        timestamp=datetime(2026, 8, 11, 20, 0, tzinfo=UTC),
        note="  legs heavy after the long run  ",
    )
    assert feeling.note == "  legs heavy after the long run  "
    assert feeling.energy is None


def test_feeling_rejects_all_empty() -> None:
    """No rating and no note is not an observation."""
    with pytest.raises(ValueError, match="at least one"):
        SubjectiveFeeling(
            id=1,
            timestamp=datetime(2026, 8, 11, 20, 0, tzinfo=UTC),
        )


def test_feeling_rejects_blank_note_without_ratings() -> None:
    """Whitespace-only notes do not satisfy the observation requirement."""
    with pytest.raises(ValueError, match="at least one"):
        SubjectiveFeeling(
            id=1,
            timestamp=datetime(2026, 8, 11, 20, 0, tzinfo=UTC),
            note="   ",
        )


def test_feeling_rejects_bool_rating() -> None:
    """Booleans are not real 1..5 ratings."""
    with pytest.raises(TypeError):
        SubjectiveFeeling(
            id=1,
            timestamp=datetime(2026, 8, 11, 20, 0, tzinfo=UTC),
            energy=True,
        )


# ---------------------------------------------------------------------------
# TrainingPlan — duplicate week_start
# ---------------------------------------------------------------------------


def test_training_plan_rejects_duplicate_week_starts() -> None:
    """Two weeks with same Monday week_start raise ValueError."""
    monday = date(2026, 8, 10)
    weeks = [
        PlanWeek(week_start=monday, outline=None, targets=[]),
        PlanWeek(week_start=monday, outline="second", targets=[]),
    ]
    with pytest.raises(ValueError):
        TrainingPlan(id=1, title="Base", weeks=weeks, goal_ids=[])
