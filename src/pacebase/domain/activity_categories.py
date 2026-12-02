"""Pure classifier mapping provider activity types to domain sport categories.

Approved categories (exactly six):
- ``running`` — run, trailrun, treadmill
- ``cycling`` — ride, gravelride, mountainbike, virtualride
- ``swimming`` — swim, poolswim, openwaterswim
- ``strength`` — weighttraining, strengthtraining
- ``walking_hiking`` — walk, hike
- ``other`` — None, blank, unmapped, and the raw sentinel ``"unknown"``

The classifier is case-insensitive and trims surrounding whitespace before
matching. ``is_running_activity_type`` is a thin convenience predicate
backed by ``category_for_activity_type``.
"""

from __future__ import annotations

from typing import Final, Literal

ActivityCategory = Literal[
    "running",
    "cycling",
    "swimming",
    "strength",
    "walking_hiking",
    "other",
]

_VALID_CATEGORIES: Final[frozenset[str]] = frozenset(
    {"running", "cycling", "swimming", "strength", "walking_hiking", "other"}
)

# Canonical ordering for iteration / by_category keys.
CATEGORY_ORDER: Final[tuple[ActivityCategory, ...]] = (
    "running",
    "cycling",
    "swimming",
    "strength",
    "walking_hiking",
    "other",
)

_RUNNING_TYPES: Final[frozenset[str]] = frozenset({"run", "trailrun", "treadmill"})


def category_for_activity_type(activity_type: str | None) -> ActivityCategory:
    """Return the domain sport category for ``activity_type``.

    ``None``, blank, and unmapped strings fall back to ``"other"``. The
    raw provider sentinel ``"unknown"`` is also classified as ``"other"``.
    Matching normalises by ``strip().lower()`` so caller-provided casing
    and surrounding whitespace never change the result.
    """
    if activity_type is None:
        return "other"
    if not isinstance(activity_type, str):  # defensive against non-str inputs
        return "other"
    normalized = activity_type.strip().lower()
    if not normalized:
        return "other"
    if normalized in _RUNNING_TYPES:
        return "running"
    if normalized in {"ride", "gravelride", "mountainbike", "virtualride"}:
        return "cycling"
    if normalized in {"swim", "poolswim", "openwaterswim"}:
        return "swimming"
    if normalized in {"weighttraining", "strengthtraining"}:
        return "strength"
    if normalized in {"walk", "hike"}:
        return "walking_hiking"
    return "other"


def is_running_activity_type(activity_type: str | None) -> bool:
    """Return ``True`` only when ``activity_type`` classifies as running."""
    return category_for_activity_type(activity_type) == "running"
