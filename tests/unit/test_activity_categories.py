"""Unit tests for the sport-category domain mapping.

Approved public API (must not exist yet):
- ``pacebase.domain.activity_categories.ActivityCategory`` — exactly
  running, cycling, swimming, strength, walking_hiking, other
- ``category_for_activity_type(activity_type: str | None) -> ActivityCategory``
- ``is_running_activity_type(activity_type: str | None) -> bool``

Covers:
- Provider type strings map to their canonical category
- Running predicate is True only for run-category types
- Missing, blank, and unmapped types fall back to ``other``
- Case and surrounding whitespace are normalized before matching
"""

from __future__ import annotations

import pytest

from pacebase.domain.activity_categories import (  # type: ignore[import-not-found]
    ActivityCategory,
    category_for_activity_type,
    is_running_activity_type,
)

CATEGORIES = frozenset({"running", "cycling", "swimming", "strength", "walking_hiking", "other"})


@pytest.mark.parametrize(
    ("activity_type", "expected"),
    [
        ("run", "running"),
        ("trailrun", "running"),
        ("treadmill", "running"),
        ("ride", "cycling"),
        ("gravelride", "cycling"),
        ("mountainbike", "cycling"),
        ("virtualride", "cycling"),
        ("swim", "swimming"),
        ("poolswim", "swimming"),
        ("openwaterswim", "swimming"),
        ("weighttraining", "strength"),
        ("strengthtraining", "strength"),
        ("walk", "walking_hiking"),
        ("hike", "walking_hiking"),
        (None, "other"),
        ("", "other"),
        ("   ", "other"),
        ("yoga", "other"),
    ],
)
def test_category_for_activity_type(activity_type: str | None, expected: ActivityCategory) -> None:
    """Each provider type string maps to its canonical category."""
    assert category_for_activity_type(activity_type) == expected


@pytest.mark.parametrize(
    ("activity_type", "expected"),
    [
        ("run", True),
        ("trailrun", True),
        ("treadmill", True),
        ("ride", False),
        ("gravelride", False),
        ("mountainbike", False),
        ("virtualride", False),
        ("swim", False),
        ("poolswim", False),
        ("openwaterswim", False),
        ("weighttraining", False),
        ("strengthtraining", False),
        ("walk", False),
        ("hike", False),
        (None, False),
        ("", False),
        ("   ", False),
        ("yoga", False),
    ],
)
def test_is_running_activity_type(activity_type: str | None, expected: bool) -> None:
    """Running predicate is True only for run-category types."""
    assert is_running_activity_type(activity_type) is expected


@pytest.mark.parametrize(
    ("activity_type", "expected"),
    [
        (" TrailRun ", "running"),
        ("  RIDE", "cycling"),
        ("Swim ", "swimming"),
        ("\tWeightTraining\n", "strength"),
        ("  Hike  ", "walking_hiking"),
        (" YOGA ", "other"),
    ],
)
def test_category_normalizes_case_and_whitespace(
    activity_type: str | None, expected: ActivityCategory
) -> None:
    """Case and surrounding whitespace normalize before matching."""
    assert category_for_activity_type(activity_type) == expected


def test_category_mapping_covers_exactly_six_values() -> None:
    """Every reachable category is one of the six domain categories."""
    seen = {
        category_for_activity_type(t)
        for t in (
            "run",
            "trailrun",
            "treadmill",
            "ride",
            "gravelride",
            "mountainbike",
            "virtualride",
            "swim",
            "poolswim",
            "openwaterswim",
            "weighttraining",
            "strengthtraining",
            "walk",
            "hike",
            None,
            "",
            "   ",
            "yoga",
        )
    }
    assert seen == CATEGORIES
