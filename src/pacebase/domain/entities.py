"""Domain entities — frozen, keyword-only dataclasses representing core fitness records."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from pacebase.domain.activity_categories import (
    ActivityCategory,
    category_for_activity_type,
)


@dataclass(frozen=True, kw_only=True)
class Activity:
    """A normalized activity record.

    Identity is exactly ``(source, external_id)``. All optional metrics
    are explicit ``None`` when not reported by the provider — never
    defaulted to zero. ``id`` is the internal SQLite primary key set
    by the repository; it is ``None`` for unpersisted entities.

    ``activity_type`` is the raw provider-supplied string (or the
    ``"unknown"`` sentinel). The derived ``category`` is computed
    on demand by the pure classifier and never stored — keeping the
    canonical projection unchanged while exposing a domain category
    for analytics and MCP reads.
    """

    id: int | None = None
    source: str = "intervals"
    external_id: str = ""
    activity_type: str = ""
    start_time: datetime | None = None
    source_updated_at: datetime | None = None
    duration: int | None = None  # seconds
    distance: float | None = None  # meters
    elevation_gain: float | None = None  # meters
    average_hr: int | None = None
    max_hr: int | None = None
    average_pace: float | None = None  # seconds per km
    average_speed: float | None = None  # m/s
    training_load: float | None = None
    perceived_effort: int | None = None

    @property
    def identity(self) -> tuple[str, str]:
        """Identity tuple ``(source, external_id)``."""
        return (self.source, self.external_id)

    @property
    def category(self) -> ActivityCategory:
        """Derived domain sport category from ``activity_type``.

        Pure: never mutates the activity or creates storage state.
        Delegates to the stateless classifier.
        """
        return category_for_activity_type(self.activity_type)


@dataclass(frozen=True, kw_only=True)
class ActivityStream:
    """A single HR or pace stream sample for an activity.

    Streams are only retained for run-type activities.
    """

    id: int | None = None
    activity_id: int = 0
    type: str = "hr"  # 'hr' or 'pace'
    timestamp: datetime | None = None
    value: float = 0.0


@dataclass(frozen=True, kw_only=True)
class DailyWellness:
    """A daily wellness record.

    Date is the athlete's local calendar date. Source timestamps
    are retained in their original form. Missing metrics remain
    explicit ``None``, never zero.
    """

    id: int | None = None
    date: date | None = None
    source_updated_at: datetime | None = None
    resting_hr: int | None = None
    hrv: int | None = None
    sleep_duration: float | None = None  # hours
    sleep_score: float | None = None
    stress: float | None = None
    readiness: float | None = None
    weight: float | None = None  # kg
    vo2max: float | None = None


@dataclass(frozen=True, kw_only=True)
class RawPayload:
    """An immutable record of an upstream provider payload.

    Each fetch appends a new row. The original JSON is preserved
    with retrieval provenance for reproducible calculations.
    """

    id: int | None = None
    source: str = ""
    entity_type: str = ""  # 'activity' | 'wellness'
    entity_external_id: str = ""
    fetch_time: datetime | None = None
    payload_json: str = ""
    request_path: str = ""
    request_cursor: str | None = None


@dataclass(frozen=True, kw_only=True)
class SyncRun:
    """A sync invocation lifecycle record."""

    id: int | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    status: str = "started"  # 'started' | 'succeeded' | 'failed' | 'partial-failure'
    error_summary: str | None = None


@dataclass(frozen=True, kw_only=True)
class SyncCursor:
    """Per-dataset incremental sync checkpoint."""

    id: int | None = None
    dataset: str = ""
    last_cursor_value: str = ""
    last_synced_at: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class SyncItemError:
    """A per-record sync error that does not abort the run."""

    entity_type: str = ""
    external_id: str = ""
    message: str = ""


@dataclass(frozen=True, kw_only=True)
class RunStreams:
    """HR and pace stream samples for a single run activity.

    Each sample is a tuple ``(timestamp, value)``. ``pace`` is
    seconds per kilometre; ``hr`` is beats per minute.
    """

    hr: list[tuple[datetime, float]] = field(default_factory=list)
    pace: list[tuple[datetime, float]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Planning entities
# ---------------------------------------------------------------------------

_GOAL_STATUSES = frozenset({"active", "completed", "archived"})
_PLAN_TARGET_KINDS = frozenset({"long_run", "speed", "strength"})


@dataclass(frozen=True, kw_only=True)
class GpxRoute:
    """Parsed GPX route data.

    Raw XML is held internally for retrieval by the parser; ``route_geojson``
    is the canonical GeoJSON LineString representation. ``raw_xml`` is
    private — never expose outside the application/adapter boundary.

    ``distance_m`` and ``ascent_m`` are nullable: ``None`` means the GPX
    did not provide that measurement (e.g. track points without
    ``<ele>``). Missing metrics must never be defaulted to zero — that
    would silently erase caller-supplied or analytic values.
    """

    raw_xml: str = ""
    distance_m: float | None = None
    ascent_m: float | None = None
    route_geojson: dict[str, object] | None = None


@dataclass(frozen=True, kw_only=True)
class Goal:
    """A goal (e.g. a target race) the athlete is working toward.

    ``event`` is the identity (e.g. ``"UTMB"``). The goal may optionally
    carry a parsed GPX route — distance/ascent surface on the goal so
    downstream analytics can read them directly. ``gpx_xml`` is the
    raw XML retained for re-parse; the parsed ``route`` is the
    normalised geometry/distance/ascent. Soft delete: ``deleted_at``
    hides the goal from standard listing while preserving historic
    plan links.
    """

    id: int | None = None
    event: str = ""
    target_date: date | None = None
    distance_m: float | None = None
    ascent_m: float | None = None
    status: str = "active"
    gpx_xml: str | None = None
    route: GpxRoute | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    deleted_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.status not in _GOAL_STATUSES:
            raise ValueError(
                f"goal status must be one of {sorted(_GOAL_STATUSES)}, got {self.status!r}"
            )
        if self.distance_m is not None and self.distance_m < 0:
            raise ValueError(f"distance_m must be non-negative, got {self.distance_m}")
        if self.ascent_m is not None and self.ascent_m < 0:
            raise ValueError(f"ascent_m must be non-negative, got {self.ascent_m}")


@dataclass(frozen=True, kw_only=True)
class PlanTarget:
    """A single prescribed session within a plan week."""

    kind: str = ""
    distance_m: float | None = None
    duration_s: int | None = None
    ascent_m: float | None = None
    description: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in _PLAN_TARGET_KINDS:
            raise ValueError(
                f"plan target kind must be one of {sorted(_PLAN_TARGET_KINDS)}, got {self.kind!r}"
            )
        if self.distance_m is not None and self.distance_m < 0:
            raise ValueError(f"distance_m must be non-negative, got {self.distance_m}")
        if self.duration_s is not None and self.duration_s <= 0:
            raise ValueError(f"duration_s must be positive, got {self.duration_s}")
        if self.ascent_m is not None and self.ascent_m < 0:
            raise ValueError(f"ascent_m must be non-negative, got {self.ascent_m}")


@dataclass(frozen=True, kw_only=True)
class PlanWeek:
    """A single Monday-anchored week in a training plan."""

    week_start: date | None = None
    outline: str | None = None
    targets: list[PlanTarget] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.week_start is None:
            raise ValueError("week_start must be a Monday")
        # Monday == 0 in weekday() (Mon=0, Sun=6)
        if self.week_start.weekday() != 0:
            raise ValueError(f"week_start must be a Monday, got {self.week_start.isoformat()}")


@dataclass(frozen=True, kw_only=True)
class TrainingPlan:
    """A multi-week training plan with optional goal links.

    Plans use hard delete — there is no ``deleted_at`` field. Update
    replaces the full nested structure (weeks, targets, links) atomically.
    """

    id: int | None = None
    title: str = ""
    description: str | None = None
    weeks: list[PlanWeek] = field(default_factory=list)
    goal_ids: list[int] = field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        seen: set[date] = set()
        for week in self.weeks:
            if week.week_start is None:
                continue
            if week.week_start in seen:
                raise ValueError(
                    f"duplicate week_start {week.week_start.isoformat()} in training plan"
                )
            seen.add(week.week_start)


@dataclass(frozen=True, kw_only=True)
class SubjectiveFeeling:
    """A subjective feeling record (energy, sleep, soreness, stress, motivation).

    Scores are integers 1..5 inclusive. Multiple records per day are
    allowed. Hard delete — no ``deleted_at``. Timestamps must be
    timezone-aware.
    """

    id: int | None = None
    timestamp: datetime | None = None
    energy: int = 3
    sleep_quality: int = 3
    soreness: int = 3
    stress: int = 3
    motivation: int = 3
    note: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        for name in ("energy", "sleep_quality", "soreness", "stress", "motivation"):
            value = getattr(self, name)
            if not isinstance(value, int):
                raise TypeError(f"{name} must be an integer in 1..5, got {value!r}")
            if not (1 <= value <= 5):
                raise ValueError(f"{name} must be in 1..5, got {value}")
        if self.timestamp is not None and self.timestamp.tzinfo is None:
            raise ValueError("subjective feeling timestamp must be timezone-aware")
