"""Domain entities — frozen, keyword-only dataclasses representing core fitness records."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from pacebase.domain.activity_categories import (
    CATEGORY_ORDER,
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
    provider_type: str | None = None
    parent_external_id: str | None = None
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
    metrics: Mapping[str, float | int | str | None] = field(
        default_factory=dict, repr=False, hash=False
    )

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


# Known HRV measurement types. Operator configuration may label a generic
# provider ``hrv`` value with one of these; anything else is invalid.
HRV_MEASUREMENT_TYPES: frozenset[str] = frozenset({"rmssd", "sdnn"})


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
    hrv_type: str | None = None  # Statistic or provider-specific series identifier
    sleep_duration: float | None = None  # hours
    sleep_score: float | None = None
    stress: float | None = None
    readiness: float | None = None
    weight: float | None = None  # kg
    vo2max: float | None = None
    metrics: Mapping[str, float | int | str | None] = field(
        default_factory=dict, repr=False, hash=False
    )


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


_DATASET_NAMES = frozenset({"activities", "wellness"})
_DATASET_REQUEST_KINDS = frozenset({"scheduled", "reimport"})
_DATASET_SYNC_OUTCOMES = frozenset({"clean", "partial", "failed"})


@dataclass(frozen=True, kw_only=True)
class DatasetSyncAttempt:
    """One persisted per-dataset fetch attempt with its requested bounds.

    ``outcome`` is ``None`` only while an attempt is in progress. A row
    that never receives a terminal outcome represents an interrupted
    attempt; an absent row represents unknown/legacy metadata.
    """

    id: int | None = None
    dataset: str = ""
    request_kind: str = "scheduled"
    requested_start: date | None = None
    requested_end: date | None = None
    attempted_at: datetime | None = None
    completed_at: datetime | None = None
    outcome: str | None = None
    error_reason: str | None = None

    def __post_init__(self) -> None:
        if self.dataset not in _DATASET_NAMES:
            raise ValueError(
                f"dataset must be one of {sorted(_DATASET_NAMES)}, got {self.dataset!r}"
            )
        if self.request_kind not in _DATASET_REQUEST_KINDS:
            raise ValueError(
                f"request_kind must be one of {sorted(_DATASET_REQUEST_KINDS)}, "
                f"got {self.request_kind!r}"
            )
        if self.outcome is not None and self.outcome not in _DATASET_SYNC_OUTCOMES:
            raise ValueError(
                f"outcome must be None or one of {sorted(_DATASET_SYNC_OUTCOMES)}, "
                f"got {self.outcome!r}"
            )
        if (
            self.requested_start is not None
            and self.requested_end is not None
            and self.requested_start > self.requested_end
        ):
            raise ValueError(
                "requested_start must be on or before requested_end "
                f"({self.requested_start} > {self.requested_end})"
            )


@dataclass(frozen=True, kw_only=True)
class DatasetCoverage:
    """An inclusive date interval proven covered by a clean dataset fetch."""

    dataset: str = ""
    start: date | None = None
    end: date | None = None

    def __post_init__(self) -> None:
        if self.dataset not in _DATASET_NAMES:
            raise ValueError(
                f"dataset must be one of {sorted(_DATASET_NAMES)}, got {self.dataset!r}"
            )
        if self.start is not None and self.end is not None and self.start > self.end:
            raise ValueError(f"coverage start must be <= end ({self.start} > {self.end})")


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

    fit_samples: list[dict[str, Any]] = field(default_factory=list)
    fit_laps: list[dict[str, Any]] = field(default_factory=list)
    fit_sessions: list[dict[str, Any]] = field(default_factory=list)
    fit_events: list[dict[str, Any]] = field(default_factory=list)
    dynamics: Mapping[str, float] = field(default_factory=dict)
    decode_failed: bool = False
    raw_payload: RawPayload | None = field(default=None, repr=False)
    hr: list[tuple[datetime, float]] = field(default_factory=list)
    pace: list[tuple[datetime, float]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Planning entities
# ---------------------------------------------------------------------------

_GOAL_STATUSES = frozenset({"active", "completed", "archived", "draft", "cancelled"})
_GOAL_TYPES = frozenset({"race", "volume", "consistency", "performance"})
_GOAL_PRIORITIES = frozenset({"A", "B", "C"})
# Provenance for the effective race distance/ascent. ``official`` is a
# caller-supplied event value, ``gpx`` is derived from the stored GPX and
# ``legacy_unknown`` marks rows migrated from a schema that never recorded
# where the effective value came from. ``legacy_unknown`` is never written by
# new application code; it only describes unverifiable history.
_GOAL_MEASUREMENT_SOURCES = frozenset({"official", "gpx", "legacy_unknown"})
_GOAL_METRICS = frozenset(
    {
        "run_distance",
        "run_duration",
        "run_elevation_gain",
        "run_session_count",
        "strength_session_count",
    }
)
_GOAL_UNITS = frozenset({"m", "s", "count"})
_GOAL_PERIODS = frozenset({"calendar_week", "calendar_month", "once"})
_GOAL_METRIC_UNITS = {
    "run_distance": "m",
    "run_duration": "s",
    "run_elevation_gain": "m",
    "run_session_count": "count",
    "strength_session_count": "count",
}
_GOAL_METRIC_CATEGORIES = {
    "run_distance": "running",
    "run_duration": "running",
    "run_elevation_gain": "running",
    "run_session_count": "running",
    "strength_session_count": "strength",
}
_COUNT_METRICS = frozenset({"run_session_count", "strength_session_count"})
_MEASURABLE_GOAL_TYPES = frozenset({"volume", "consistency"})
_PLAN_TARGET_KINDS = frozenset({"long_run", "speed", "strength"})
_PLAN_STATUSES = frozenset({"draft", "active", "completed", "archived"})
_RACE_RESULT_STATUSES = frozenset({"finished", "dnf", "dns", "unknown"})
_WORKOUT_TYPES = frozenset(
    {
        "easy",
        "recovery",
        "long",
        "intervals",
        "threshold",
        "hills",
        "trail",
        "race",
        "strength",
        "mobility",
        "cross_training",
        "rest",
        "other",
    }
)
_WORKOUT_PRIORITIES = frozenset({"low", "normal", "high"})
_WORKOUT_STATUSES = frozenset({"planned", "completed", "modified", "skipped", "cancelled"})
_LINK_METHODS = frozenset({"manual", "explicit", "suggested"})
_COMPLETION_METHODS = frozenset({"linked_activity", "manual_untracked"})
_INTENSITY_METHODS = frozenset(
    {
        "rpe",
        "heart_rate_zone",
        "pace_zone",
        "power_zone",
        "heart_rate",
        "pace",
        "power",
    }
)
_ZONE_INTENSITY_METHODS = frozenset(
    {"heart_rate_zone", "pace_zone", "power_zone", "heart_rate", "pace", "power"}
)
_RPE_SCALE_PATTERN = re.compile(r"^\s*(?P<low>\d+(?:\.\d+)?)\s*-\s*(?P<high>\d+(?:\.\d+)?)\s*$")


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
    """A goal the athlete is working toward.

    ``event`` is the identity/title (e.g. ``"UTMB"``). Legacy race goals
    keep ``goal_type='race'`` with a required ``target_date`` and the
    existing distance/ascent/GPX fields. Non-race goals add typed detail
    (metric, unit, calendar period and optional target range) without a
    second goal store. ``gpx_xml`` is raw XML retained for re-parse; the
    parsed ``route`` is the normalised geometry/distance/ascent and is
    never exposed raw by MCP. Soft delete preserves historic plan links.

    ``distance_m``/``ascent_m`` remain the legacy *effective* measurements
    used by existing consumers (a GPX override still wins there). The
    ``official_distance_m``/``official_ascent_m`` fields preserve the
    caller-supplied event values independently, so a GPX-derived override
    never erases an official measurement. ``distance_source``/``ascent_source``
    record which origin produced the effective value: ``"official"``,
    ``"gpx"`` or ``"legacy_unknown"`` for pre-v13 rows whose origin cannot be
    reconstructed. ``None`` means no measurement is recorded.
    """

    id: int | None = None
    event: str = ""
    target_date: date | None = None
    distance_m: float | None = None
    ascent_m: float | None = None
    official_distance_m: float | None = None
    official_ascent_m: float | None = None
    distance_source: str | None = None
    ascent_source: str | None = None
    status: str = "active"
    gpx_xml: str | None = None
    route: GpxRoute | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    deleted_at: datetime | None = None
    goal_type: str = "race"
    priority: str | None = None
    effective_start: date | None = None
    notes: str | None = None
    category: str | None = None
    terrain: str | None = None
    target_time_s: int | None = None
    completion_objective: str | None = None
    event_url: str | None = None
    metric: str | None = None
    unit: str | None = None
    period: str | None = None
    target_min: float | None = None
    target_max: float | None = None

    def __post_init__(self) -> None:
        if self.status not in _GOAL_STATUSES:
            raise ValueError(
                f"goal status must be one of {sorted(_GOAL_STATUSES)}, got {self.status!r}"
            )
        if self.goal_type not in _GOAL_TYPES:
            raise ValueError(
                f"goal_type must be one of {sorted(_GOAL_TYPES)}, got {self.goal_type!r}"
            )
        if self.priority is not None and self.priority not in _GOAL_PRIORITIES:
            raise ValueError(
                f"goal priority must be one of {sorted(_GOAL_PRIORITIES)}, got {self.priority!r}"
            )
        if self.distance_m is not None and self.distance_m < 0:
            raise ValueError(f"distance_m must be non-negative, got {self.distance_m}")
        if self.ascent_m is not None and self.ascent_m < 0:
            raise ValueError(f"ascent_m must be non-negative, got {self.ascent_m}")
        for name in ("official_distance_m", "official_ascent_m"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} must be non-negative, got {value}")
        for name in ("distance_source", "ascent_source"):
            value = getattr(self, name)
            if value is not None and value not in _GOAL_MEASUREMENT_SOURCES:
                raise ValueError(
                    f"{name} must be one of {sorted(_GOAL_MEASUREMENT_SOURCES)}, got {value!r}"
                )
        # A recorded source describes a measurement; it may not outlive the
        # value it explains. ``legacy_unknown`` is exempt so migrated rows that
        # only ever had an effective value stay loadable.
        for source_name, value_name in (
            ("distance_source", "distance_m"),
            ("ascent_source", "ascent_m"),
        ):
            source = getattr(self, source_name)
            if source in {"official", "gpx"} and getattr(self, value_name) is None:
                raise ValueError(f"{source_name}={source!r} requires a {value_name} value")
        if self.target_date is not None and type(self.target_date) is not date:
            raise ValueError("target_date must be a date or None")
        if self.effective_start is not None and type(self.effective_start) is not date:
            raise ValueError("effective_start must be a date or None")
        if (
            self.target_date is not None
            and self.effective_start is not None
            and self.target_date < self.effective_start
        ):
            raise ValueError("target_date must be on or after effective_start")
        if self.target_time_s is not None and (
            isinstance(self.target_time_s, bool)
            or not isinstance(self.target_time_s, int)
            or self.target_time_s <= 0
        ):
            raise ValueError(
                f"target_time_s must be a positive integer, got {self.target_time_s!r}"
            )
        if self.category is not None and self.category not in CATEGORY_ORDER:
            raise ValueError(
                f"goal category must be one of {sorted(CATEGORY_ORDER)}, got {self.category!r}"
            )
        # Optional text is allowed to be blank when loading rows persisted by
        # earlier versions. New writes validate non-blank values in the
        # planning service instead of rejecting existing history on read.
        for name in ("notes", "terrain", "completion_objective", "event_url"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name} must be a string or None")

        if self.metric is not None and self.metric not in _GOAL_METRICS:
            raise ValueError(f"metric must be one of {sorted(_GOAL_METRICS)}, got {self.metric!r}")
        if self.unit is not None and self.unit not in _GOAL_UNITS:
            raise ValueError(f"unit must be one of {sorted(_GOAL_UNITS)}, got {self.unit!r}")
        if self.period is not None and self.period not in _GOAL_PERIODS:
            raise ValueError(f"period must be one of {sorted(_GOAL_PERIODS)}, got {self.period!r}")
        if self.metric is not None:
            if self.unit is None:
                raise ValueError("unit is required when metric is set")
            expected_unit = _GOAL_METRIC_UNITS[self.metric]
            if self.unit != expected_unit:
                raise ValueError(
                    f"metric {self.metric!r} requires unit {expected_unit!r}, got {self.unit!r}"
                )
            expected_category = _GOAL_METRIC_CATEGORIES[self.metric]
            if self.category is not None and self.category != expected_category:
                raise ValueError(
                    f"metric {self.metric!r} is incompatible with category "
                    f"{self.category!r} (expected {expected_category!r})"
                )
        elif self.unit is not None:
            raise ValueError("unit requires a metric")

        for name in ("target_min", "target_max"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise TypeError(f"{name} must be a finite number or None")
            if not math.isfinite(float(value)):
                raise ValueError(f"{name} must be finite")
            if value < 0:
                raise ValueError(f"{name} must be non-negative, got {value}")
            if self.metric in _COUNT_METRICS and not float(value).is_integer():
                raise ValueError(
                    f"{name} must be a whole number for count metric {self.metric!r}, got {value!r}"
                )
        if (
            self.target_min is not None
            and self.target_max is not None
            and self.target_min > self.target_max
        ):
            raise ValueError("target_min must be <= target_max")

        if self.goal_type == "race" and self.target_date is None:
            raise ValueError("race goals require target_date")
        if self.goal_type in _MEASURABLE_GOAL_TYPES:
            if self.metric is None or self.period is None:
                raise ValueError(f"{self.goal_type} goals require metric and period")
            if self.target_min is None and self.target_max is None:
                raise ValueError(f"{self.goal_type} goals require target_min and/or target_max")
            if self.period == "once" and self.effective_start is None:
                raise ValueError("one-off measurable goals require effective_start")


@dataclass(frozen=True, kw_only=True)
class RaceResult:
    """An explicit actual result linked to one race goal.

    A result is either a recorded activity reference, an explicitly reported
    outcome, or both. It is never inferred from a date or distance match, and
    it never changes the goal's status automatically. ``official_result`` is a
    caller-supplied label (for example an official finish time or placing);
    ``elapsed_time_s`` remains the machine-readable duration. ``is_primary``
    marks the single result used for retrospective aggregation when multiple
    recordings exist. Missing fields stay ``None``.
    """

    id: int | None = None
    goal_id: int = 0
    activity_source: str | None = None
    external_activity_id: str | None = None
    completion_status: str = "unknown"
    elapsed_time_s: int | None = None
    official_result: str | None = None
    notes: str | None = None
    source: str = "manual"
    recorded_at: datetime | None = None
    is_primary: bool = False
    invalidated_at: datetime | None = None
    invalidation_reason: str | None = None
    corrected_at: datetime | None = None
    correction_reason: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.id is not None and (
            isinstance(self.id, bool) or not isinstance(self.id, int) or self.id <= 0
        ):
            raise ValueError(f"race result id must be a positive integer, got {self.id!r}")
        if isinstance(self.goal_id, bool) or not isinstance(self.goal_id, int) or self.goal_id <= 0:
            raise ValueError(
                f"race result goal_id must be a positive integer, got {self.goal_id!r}"
            )
        has_source = self.activity_source is not None
        has_external = self.external_activity_id is not None
        if has_source != has_external:
            raise ValueError(
                "race result activity_source and external_activity_id must be provided together"
            )
        if has_source:
            _require_text(self.activity_source, "race result activity_source")
            _require_text(self.external_activity_id, "race result external_activity_id")
        if self.completion_status not in _RACE_RESULT_STATUSES:
            raise ValueError(
                "race result completion_status must be one of "
                f"{sorted(_RACE_RESULT_STATUSES)}, got {self.completion_status!r}"
            )
        if self.elapsed_time_s is not None:
            _require_positive_duration(self.elapsed_time_s, "race result elapsed_time_s")
        _require_optional_text(self.official_result, "race result official_result")
        _require_optional_text(self.notes, "race result notes")
        _require_text(self.source, "race result source")
        if self.recorded_at is None or self.recorded_at.tzinfo is None:
            raise ValueError("race result recorded_at must be a timezone-aware datetime")
        for name in ("created_at", "updated_at"):
            value = getattr(self, name)
            if value is not None and value.tzinfo is None:
                raise ValueError(f"race result {name} must be timezone-aware")
        for name in ("invalidated_at", "corrected_at"):
            value = getattr(self, name)
            if value is not None and value.tzinfo is None:
                raise ValueError(f"race result {name} must be timezone-aware")
        _require_optional_text(self.invalidation_reason, "race result invalidation_reason")
        _require_optional_text(self.correction_reason, "race result correction_reason")
        if (self.invalidated_at is None) != (self.invalidation_reason is None):
            raise ValueError(
                "race result invalidated_at and invalidation_reason must be set together"
            )
        if not isinstance(self.is_primary, bool):
            raise TypeError("race result is_primary must be a boolean")
        if self.invalidated_at is not None and self.is_primary:
            raise ValueError("an invalidated race result cannot be primary")
        has_evidence = (
            has_source
            or self.completion_status != "unknown"
            or self.elapsed_time_s is not None
            or self.official_result is not None
            or self.notes is not None
        )
        if not has_evidence:
            raise ValueError(
                "race result requires an activity reference or an explicit reported outcome"
            )

    @property
    def evidence_type(self) -> str:
        """Return how the result was established, without guessing."""
        if self.activity_source is not None and self.external_activity_id is not None:
            return "recorded_activity"
        return "reported_result"


_RACE_RESULT_PATCH_KEYS = frozenset(
    {
        "activity_source",
        "external_activity_id",
        "completion_status",
        "elapsed_time_s",
        "official_result",
        "notes",
        "source",
        "recorded_at",
        "is_primary",
    }
)
_RACE_RESULT_IDENTITY_KEYS = frozenset({"activity_source", "external_activity_id"})


def apply_race_result_patch(
    result: RaceResult,
    patch: Mapping[str, object],
) -> RaceResult:
    """Return a corrected result; omitted keys keep their stored value.

    A present ``None`` explicitly clears ``elapsed_time_s``, ``official_result``
    or ``notes``. ``completion_status``, ``source`` and ``recorded_at`` cannot be
    cleared. The activity identity is patched as a pair: both keys must be
    supplied together, either as two strings to attach/replace the linked
    activity or as two ``None`` values to unlink it. ``is_primary`` is mutable.
    Invalidation is not a generic patch field; it is owned by the narrow
    retraction use case. The resulting record must still satisfy every domain
    invariant, including the "an activity reference or reported outcome is
    required" rule.
    """
    if not isinstance(patch, Mapping):
        raise TypeError(f"patch must be a mapping, got {patch!r}")
    unknown = set(patch) - _RACE_RESULT_PATCH_KEYS
    if unknown:
        raise ValueError(f"unsupported race result fields: {sorted(unknown)}")
    provided_identity = _RACE_RESULT_IDENTITY_KEYS & set(patch)
    if provided_identity and provided_identity != _RACE_RESULT_IDENTITY_KEYS:
        raise ValueError("activity_source and external_activity_id must be patched together")

    activity_source = result.activity_source
    external_activity_id = result.external_activity_id
    completion_status = result.completion_status
    elapsed_time_s = result.elapsed_time_s
    official_result = result.official_result
    notes = result.notes
    source = result.source
    recorded_at = result.recorded_at
    is_primary = result.is_primary

    for key, value in patch.items():
        if key == "activity_source":
            activity_source = _require_optional_text(value, "race result activity_source")
        elif key == "external_activity_id":
            external_activity_id = _require_optional_text(value, "race result external_activity_id")
        elif key == "completion_status":
            completion_status = (
                _require_text(value, "race result completion_status").strip().lower()
            )
        elif key == "elapsed_time_s":
            elapsed_time_s = (
                None
                if value is None
                else _require_positive_duration(value, "race result elapsed_time_s")
            )
        elif key == "official_result":
            official_result = _require_optional_text(value, "race result official_result")
        elif key == "notes":
            notes = _require_optional_text(value, "race result notes")
        elif key == "source":
            source = _require_text(value, "race result source")
        elif key == "recorded_at":
            if not isinstance(value, datetime) or value.tzinfo is None:
                raise ValueError("race result recorded_at must be a timezone-aware datetime")
            recorded_at = value
        else:
            if not isinstance(value, bool):
                raise TypeError("race result is_primary must be a boolean")
            is_primary = value

    return replace(
        result,
        activity_source=activity_source,
        external_activity_id=external_activity_id,
        completion_status=completion_status,
        elapsed_time_s=elapsed_time_s,
        official_result=official_result,
        notes=notes,
        source=source,
        recorded_at=recorded_at,
        is_primary=is_primary,
    )


@dataclass(frozen=True, kw_only=True)
class PlanTarget:
    """A weekly target inside a plan week.

    Legacy rows use one of the three original ``kind`` values and their
    distance/duration/ascent measurements. Structured weekly objectives use
    ``metric``/``unit`` and an explicit ``min_value``, ``max_value`` and/or
    ``target_value``. The two shapes are mutually exclusive: a target is either
    a legacy kind target or a structured objective, never ambiguous.
    """

    id: int | None = None
    kind: str | None = None
    distance_m: float | None = None
    duration_s: int | None = None
    ascent_m: float | None = None
    description: str | None = None
    metric: str | None = None
    unit: str | None = None
    min_value: float | None = None
    max_value: float | None = None
    target_value: float | None = None

    def __post_init__(self) -> None:
        if self.id is not None and (
            isinstance(self.id, bool) or not isinstance(self.id, int) or self.id <= 0
        ):
            raise ValueError(f"plan target id must be a positive integer, got {self.id!r}")
        if self.kind is not None:
            if self.kind not in _PLAN_TARGET_KINDS:
                raise ValueError(
                    "plan target kind must be one of "
                    f"{sorted(_PLAN_TARGET_KINDS)}, got {self.kind!r}"
                )
            if self.metric is not None:
                raise ValueError("plan target cannot be both a legacy kind and a metric objective")
        if self.metric is not None:
            if self.metric not in _GOAL_METRICS:
                raise ValueError(
                    f"plan target metric must be one of {sorted(_GOAL_METRICS)}, "
                    f"got {self.metric!r}"
                )
            if self.unit is None:
                raise ValueError("unit is required when a plan target metric is set")
            expected_unit = _GOAL_METRIC_UNITS[self.metric]
            if self.unit != expected_unit:
                raise ValueError(
                    f"plan target metric {self.metric!r} requires unit "
                    f"{expected_unit!r}, got {self.unit!r}"
                )
        elif self.unit is not None:
            raise ValueError("plan target unit requires a metric")
        if self.kind is None and self.metric is None:
            raise ValueError("plan target requires a kind or a metric")

        if self.distance_m is not None and self.distance_m < 0:
            raise ValueError(f"distance_m must be non-negative, got {self.distance_m}")
        if self.duration_s is not None and self.duration_s <= 0:
            raise ValueError(f"duration_s must be positive, got {self.duration_s}")
        if self.ascent_m is not None and self.ascent_m < 0:
            raise ValueError(f"ascent_m must be non-negative, got {self.ascent_m}")

        values = {
            "min_value": self.min_value,
            "max_value": self.max_value,
            "target_value": self.target_value,
        }
        if self.metric is None and any(v is not None for v in values.values()):
            raise ValueError("min/max/target require a structured metric target")
        if self.metric is not None and all(v is None for v in values.values()):
            raise ValueError("structured plan target requires min, max or target")
        for name, value in values.items():
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise TypeError(f"{name} must be a finite number or None")
            if not math.isfinite(float(value)) or value < 0:
                raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
            if self.metric in _COUNT_METRICS and not float(value).is_integer():
                raise ValueError(
                    f"{name} must be a whole number for count metric {self.metric!r}, got {value!r}"
                )
        if (
            self.min_value is not None
            and self.max_value is not None
            and self.min_value > self.max_value
        ):
            raise ValueError("min_value must be <= max_value")


@dataclass(frozen=True, kw_only=True)
class TrainingBlock:
    """An optional phase/purpose block within a training plan."""

    id: int | None = None
    plan_id: int | None = None
    title: str = ""
    phase: str | None = None
    purpose: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.id is not None and (
            isinstance(self.id, bool) or not isinstance(self.id, int) or self.id <= 0
        ):
            raise ValueError(f"training block id must be a positive integer, got {self.id!r}")
        _require_text(self.title, "training block title")
        _require_optional_text(self.phase, "training block phase")
        _require_optional_text(self.purpose, "training block purpose")
        _require_date(self.start_date, "training block start_date")
        _require_date(self.end_date, "training block end_date")
        assert self.start_date is not None and self.end_date is not None
        if self.start_date > self.end_date:
            raise ValueError("training block start_date must be <= end_date")


@dataclass(frozen=True, kw_only=True)
class PlannedWorkout:
    """A scheduled or flexibly assigned session inside a plan week.

    ``scheduled_date`` is an athlete-local calendar date. ``None`` means the
    session is flexibly assigned to its week, and requires ``flexible=True``.
    Missing targets stay ``None``; they are never defaulted to zero.
    """

    id: int | None = None
    week_id: int | None = None
    plan_id: int | None = None
    week_start: date | None = None
    scheduled_date: date | None = None
    sport: str = ""
    workout_type: str = ""
    purpose: str | None = None
    description: str | None = None
    priority: str = "normal"
    flexible: bool = False
    status: str = "planned"
    activity_source: str | None = None
    external_activity_id: str | None = None
    link_method: str | None = None
    linked_at: datetime | None = None
    completion_method: str | None = None
    distance_min_m: float | None = None
    distance_max_m: float | None = None
    duration_min_s: int | None = None
    duration_max_s: int | None = None
    ascent_min_m: float | None = None
    ascent_max_m: float | None = None
    intensity_method: str | None = None
    intensity_scale: str | None = None
    intensity_unit: str | None = None
    intensity_min: float | None = None
    intensity_max: float | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.id is not None and (
            isinstance(self.id, bool) or not isinstance(self.id, int) or self.id <= 0
        ):
            raise ValueError(f"planned workout id must be a positive integer, got {self.id!r}")
        if self.week_id is not None and (
            isinstance(self.week_id, bool) or not isinstance(self.week_id, int) or self.week_id <= 0
        ):
            raise ValueError(f"week_id must be a positive integer, got {self.week_id!r}")
        if self.sport not in CATEGORY_ORDER:
            raise ValueError(
                f"workout sport must be one of {sorted(CATEGORY_ORDER)}, got {self.sport!r}"
            )
        if self.workout_type not in _WORKOUT_TYPES:
            raise ValueError(
                f"workout_type must be one of {sorted(_WORKOUT_TYPES)}, got {self.workout_type!r}"
            )
        if self.priority not in _WORKOUT_PRIORITIES:
            raise ValueError(
                f"workout priority must be one of {sorted(_WORKOUT_PRIORITIES)}, "
                f"got {self.priority!r}"
            )
        if self.status not in _WORKOUT_STATUSES:
            raise ValueError(
                f"workout status must be one of {sorted(_WORKOUT_STATUSES)}, got {self.status!r}"
            )
        self._validate_activity_link()
        if not isinstance(self.flexible, bool):
            raise TypeError("workout flexible must be a boolean")
        _require_optional_text(self.purpose, "workout purpose")
        _require_optional_text(self.description, "workout description")
        if self.scheduled_date is not None:
            _require_date(self.scheduled_date, "workout scheduled_date")
            if self.week_start is not None:
                week_end = self.week_start + timedelta(days=6)
                if not (self.week_start <= self.scheduled_date <= week_end):
                    raise ValueError(
                        f"scheduled_date {self.scheduled_date} must fall within its week "
                        f"{self.week_start}..{week_end}"
                    )
        elif not self.flexible:
            raise ValueError("an undated workout must be flexible")

        self._validate_range("distance_min_m", "distance_max_m", integer=False)
        self._validate_range("duration_min_s", "duration_max_s", integer=True)
        self._validate_range("ascent_min_m", "ascent_max_m", integer=False)
        self._validate_intensity()

    def _validate_activity_link(self) -> None:
        has_source = self.activity_source is not None
        has_external = self.external_activity_id is not None
        if has_source != has_external:
            raise ValueError("activity_source and external_activity_id must be provided together")
        if self.completion_method is not None and (
            self.completion_method not in _COMPLETION_METHODS
        ):
            raise ValueError(
                f"completion_method must be one of {sorted(_COMPLETION_METHODS)}, "
                f"got {self.completion_method!r}"
            )
        if self.linked_at is not None and self.linked_at.tzinfo is None:
            raise ValueError("workout linked_at must be timezone-aware")
        if not has_source:
            if self.link_method is not None or self.linked_at is not None:
                raise ValueError(
                    "link_method/linked_at require activity_source and external_activity_id"
                )
            if self.completion_method == "linked_activity":
                raise ValueError("linked_activity completion requires a linked activity")
            if self.completion_method == "manual_untracked" and self.status not in {
                "completed",
                "modified",
            }:
                raise ValueError(
                    "manual_untracked completion requires completed or modified status"
                )
            return

        _require_text(self.activity_source, "workout activity_source")
        _require_text(self.external_activity_id, "workout external_activity_id")
        if self.link_method is None or self.link_method not in _LINK_METHODS:
            raise ValueError(
                f"workout link_method must be one of {sorted(_LINK_METHODS)}, "
                f"got {self.link_method!r}"
            )
        if self.linked_at is None:
            raise ValueError("a linked workout requires linked_at")
        if self.link_method == "suggested":
            if self.status != "planned":
                raise ValueError(
                    "a suggested activity link must not change workout state; "
                    "status must remain 'planned'"
                )
            if self.completion_method is not None:
                raise ValueError("a suggested activity link must not declare a completion method")
            return
        if self.status not in {"completed", "modified"}:
            raise ValueError("a linked workout must be completed or modified")
        if self.completion_method != "linked_activity":
            raise ValueError("a linked workout requires completion_method='linked_activity'")

    def _validate_range(self, min_name: str, max_name: str, *, integer: bool) -> None:
        low = getattr(self, min_name)
        high = getattr(self, max_name)
        for name, value in ((min_name, low), (max_name, high)):
            if value is None:
                continue
            if integer:
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    raise ValueError(f"{name} must be a positive integer, got {value!r}")
            else:
                if isinstance(value, bool) or not isinstance(value, int | float):
                    raise TypeError(f"{name} must be a finite number or None")
                if not math.isfinite(float(value)) or value < 0:
                    raise ValueError(f"{name} must be finite and non-negative, got {value!r}")
        if low is not None and high is not None and low > high:
            raise ValueError(f"{min_name} must be <= {max_name}")

    def _validate_intensity(self) -> None:
        values = (
            self.intensity_scale,
            self.intensity_unit,
            self.intensity_min,
            self.intensity_max,
        )
        if self.intensity_method is None:
            if any(v is not None for v in values):
                raise ValueError("intensity scale/unit/range require an intensity method")
            return
        if self.intensity_method not in _INTENSITY_METHODS:
            raise ValueError(
                f"intensity_method must be one of {sorted(_INTENSITY_METHODS)}, "
                f"got {self.intensity_method!r}"
            )
        for name in ("intensity_min", "intensity_max"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise TypeError(f"{name} must be a finite number or None")
            if not math.isfinite(float(value)) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative, got {value!r}")
        if (
            self.intensity_min is not None
            and self.intensity_max is not None
            and self.intensity_min > self.intensity_max
        ):
            raise ValueError("intensity_min must be <= intensity_max")
        if self.intensity_min is None and self.intensity_max is None:
            raise ValueError("intensity target requires intensity_min and/or intensity_max")

        if self.intensity_method == "rpe":
            if not self.intensity_scale:
                raise ValueError("RPE intensity requires an explicit scale such as '0-10'")
            match = _RPE_SCALE_PATTERN.match(self.intensity_scale)
            if match is None:
                raise ValueError(
                    "RPE intensity scale must be a numeric range such as '0-10', "
                    f"got {self.intensity_scale!r}"
                )
            low = float(match.group("low"))
            high = float(match.group("high"))
            if low > high:
                raise ValueError("RPE scale low bound must be <= high bound")
            for name in ("intensity_min", "intensity_max"):
                value = getattr(self, name)
                if value is not None and not (low <= value <= high):
                    raise ValueError(
                        f"{name}={value} is outside the explicit RPE scale {self.intensity_scale!r}"
                    )
        else:
            assert self.intensity_method in _ZONE_INTENSITY_METHODS
            if not self.intensity_unit and not self.intensity_scale:
                raise ValueError(
                    "zone intensity requires an explicit scale or unit/reference "
                    "(for example 'Z2' or 'bpm')"
                )


@dataclass(frozen=True, kw_only=True)
class PlanWeek:
    """A single Monday-anchored week in a training plan.

    ``block_index`` is an input-only field used when a payload creates new
    blocks in the same request. Persisted weeks carry ``block_id`` instead.
    """

    id: int | None = None
    week_start: date | None = None
    block_id: int | None = None
    block_index: int | None = None
    purpose: str | None = None
    outline: str | None = None
    recovery_week: bool | None = None
    targets: list[PlanTarget] = field(default_factory=list)
    workouts: list[PlannedWorkout] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.week_start is None:
            raise ValueError("week_start must be a Monday")
        # Monday == 0 in weekday() (Mon=0, Sun=6)
        if self.week_start.weekday() != 0:
            raise ValueError(f"week_start must be a Monday, got {self.week_start.isoformat()}")
        if self.id is not None and (
            isinstance(self.id, bool) or not isinstance(self.id, int) or self.id <= 0
        ):
            raise ValueError(f"plan week id must be a positive integer, got {self.id!r}")
        if self.block_id is not None and (
            isinstance(self.block_id, bool)
            or not isinstance(self.block_id, int)
            or self.block_id <= 0
        ):
            raise ValueError(f"block_id must be a positive integer, got {self.block_id!r}")
        if self.block_index is not None:
            if isinstance(self.block_index, bool) or not isinstance(self.block_index, int):
                raise TypeError(f"block_index must be an integer, got {self.block_index!r}")
            if self.block_index < 0:
                raise ValueError(f"block_index must be non-negative, got {self.block_index}")
        if self.block_id is not None and self.block_index is not None:
            raise ValueError("plan week cannot set both block_id and block_index")
        _require_optional_text(self.purpose, "plan week purpose")
        if self.recovery_week is not None and not isinstance(self.recovery_week, bool):
            raise TypeError("recovery_week must be a boolean or None")
        for target in self.targets:
            if not isinstance(target, PlanTarget):
                raise TypeError("targets must contain PlanTarget values")
        for workout in self.workouts:
            if not isinstance(workout, PlannedWorkout):
                raise TypeError("workouts must contain PlannedWorkout values")


@dataclass(frozen=True, kw_only=True)
class TrainingPlan:
    """A multi-week training plan with optional goal links.

    Plans use hard delete — there is no ``deleted_at`` field. Legacy plans keep
    ``status=None`` and ``structure_version=1``. Plans created through the v2
    planning surface use ``structure_version=2`` and an explicit lifecycle
    status. Legacy full-replacement updates must not touch v2 plans.
    """

    id: int | None = None
    title: str = ""
    description: str | None = None
    weeks: list[PlanWeek] = field(default_factory=list)
    goal_ids: list[int] = field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    status: str | None = None
    version: int = 0
    structure_version: int = 1
    blocks: list[TrainingBlock] = field(default_factory=list)
    audited: bool = False
    current_revision: int = 0

    def __post_init__(self) -> None:
        if self.status is not None and self.status not in _PLAN_STATUSES:
            raise ValueError(
                f"plan status must be one of {sorted(_PLAN_STATUSES)}, got {self.status!r}"
            )
        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise TypeError("plan version must be an integer")
        if self.version < 0:
            raise ValueError("plan version must be non-negative")
        if isinstance(self.structure_version, bool) or not isinstance(self.structure_version, int):
            raise TypeError("plan structure_version must be an integer")
        if self.structure_version not in {1, 2}:
            raise ValueError(f"plan structure_version must be 1 or 2, got {self.structure_version}")
        if not isinstance(self.audited, bool):
            raise TypeError("plan audited must be a boolean")
        if isinstance(self.current_revision, bool) or not isinstance(self.current_revision, int):
            raise TypeError("plan current_revision must be an integer")
        if self.current_revision < 0:
            raise ValueError("plan current_revision must be non-negative")
        for block in self.blocks:
            if not isinstance(block, TrainingBlock):
                raise TypeError("blocks must contain TrainingBlock values")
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
class PlanRevision:
    """An immutable audited revision of a training plan.

    ``revision`` is a per-plan, monotonically increasing audit sequence number;
    ``base_version`` and ``version`` are the plan's optimistic-concurrency
    versions before and after the change. ``snapshot`` is the complete plan
    state after the revision (``None`` for compact list rows) and ``diff``
    preserves the before/after shape of every changed entity.
    """

    id: int | None = None
    plan_id: int = 0
    revision: int = 0
    base_version: int = 0
    version: int = 0
    reason: str = ""
    actor: str | None = None
    source: str | None = None
    created_at: datetime | None = None
    idempotency_key: str | None = None
    request_fingerprint: str | None = None
    snapshot: dict[str, object] | None = None
    diff: dict[str, object] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    idempotent_replay: bool = False

    def __post_init__(self) -> None:
        if self.id is not None and (
            isinstance(self.id, bool) or not isinstance(self.id, int) or self.id <= 0
        ):
            raise ValueError(f"plan revision id must be a positive integer, got {self.id!r}")
        for name in ("plan_id", "revision"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer, got {value!r}")
        for name in ("base_version", "version"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
        if self.version < self.base_version:
            raise ValueError("revision version must be >= base_version")
        _require_text(self.reason, "plan revision reason")
        _require_optional_text(self.actor, "plan revision actor")
        _require_optional_text(self.source, "plan revision source")
        if self.idempotency_key is not None:
            _require_text(self.idempotency_key, "plan revision idempotency_key")
        if self.created_at is not None and self.created_at.tzinfo is None:
            raise ValueError("plan revision created_at must be timezone-aware")
        if not isinstance(self.warnings, list) or any(
            not isinstance(item, str) for item in self.warnings
        ):
            raise TypeError("plan revision warnings must be a list of strings")
        if not isinstance(self.idempotent_replay, bool):
            raise TypeError("plan revision idempotent_replay must be a boolean")


@dataclass(frozen=True, kw_only=True)
class SubjectiveFeeling:
    """A subjective feeling record with optional 1..5 ratings.

    Every rating is optional and unknown values stay ``None`` — they are
    never fabricated or defaulted to 3. At least one real rating or a
    non-blank note is required. Multiple records per day are allowed.
    Hard delete — no ``deleted_at``. Timestamps must be timezone-aware.

    Scale direction: higher ``energy``, ``sleep_quality`` and
    ``motivation`` mean more/better; higher ``soreness`` and ``stress``
    mean more/worse. The note is free-form and is never converted into
    invented numeric scores.
    """

    id: int | None = None
    timestamp: datetime | None = None
    energy: int | None = None
    sleep_quality: int | None = None
    soreness: int | None = None
    stress: int | None = None
    motivation: int | None = None
    note: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        observed = False
        for name in ("energy", "sleep_quality", "soreness", "stress", "motivation"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer in 1..5, got {value!r}")
            if not (1 <= value <= 5):
                raise ValueError(f"{name} must be in 1..5, got {value}")
            observed = True
        if self.note is not None:
            if not isinstance(self.note, str):
                raise TypeError(f"note must be a string, got {self.note!r}")
            if self.note.strip():
                observed = True
        if not observed:
            raise ValueError(
                "subjective feeling requires at least one 1..5 rating or a non-blank note"
            )
        if self.timestamp is not None and self.timestamp.tzinfo is None:
            raise ValueError("subjective feeling timestamp must be timezone-aware")


# ---------------------------------------------------------------------------
# Athlete profile and temporary constraints
# ---------------------------------------------------------------------------

_WEEKDAY_NAMES = frozenset(
    {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}
)
_ZONE_TYPES = frozenset({"heart_rate", "pace", "intensity"})
_ZONE_SOURCES = frozenset({"manual", "provider", "derived"})
_HRV_MEASUREMENT_TYPES = frozenset({"rmssd", "sdnn"})
_HRV_REFERENCE_KINDS = frozenset({"nightly", "rolling_7d"})
_CONSTRAINT_TYPES = frozenset({"travel", "time", "load_restriction", "other"})
_PLANNING_DETAIL_LEVELS = frozenset({"outline", "weekly", "daily"})


def _require_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")
    return value


def _require_optional_text(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _require_text(value, field_name)


def _require_weekday(value: object, field_name: str) -> str:
    text = _require_text(value, field_name).lower()
    if text not in _WEEKDAY_NAMES:
        raise ValueError(f"{field_name} must be one of {sorted(_WEEKDAY_NAMES)}, got {value!r}")
    return text


def _require_text_list(value: object, field_name: str) -> list[str]:
    if not isinstance(value, list | tuple):
        raise TypeError(f"{field_name} must be a list of strings, got {value!r}")
    result: list[str] = []
    for item in value:
        result.append(_require_text(item, f"{field_name} item"))
    if len(result) != len(set(result)):
        raise ValueError(f"{field_name} must not contain duplicates")
    return result


def _require_weekday_list(value: object, field_name: str) -> list[str]:
    if not isinstance(value, list | tuple):
        raise TypeError(f"{field_name} must be a list of weekday names, got {value!r}")
    result: list[str] = []
    for item in value:
        result.append(_require_weekday(item, f"{field_name} item"))
    if len(result) != len(set(result)):
        raise ValueError(f"{field_name} must not contain duplicates")
    return result


def _require_number(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{field_name} must be a finite number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")
    return number


def _require_positive_duration(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be a positive integer, got {value!r}")
    if value <= 0:
        raise ValueError(f"{field_name} must be positive, got {value}")
    return value


def _require_date(value: object, field_name: str) -> date:
    if type(value) is not date:
        raise ValueError(f"{field_name} must be a date, got {value!r}")
    return value


@dataclass(frozen=True, kw_only=True)
class AvailabilityWindow:
    """An athlete-local weekday with an optional typical duration range."""

    day: str
    min_duration_s: int | None = None
    max_duration_s: int | None = None

    def __post_init__(self) -> None:
        _require_weekday(self.day, "availability day")
        if self.min_duration_s is not None:
            _require_positive_duration(self.min_duration_s, "min_duration_s")
        if self.max_duration_s is not None:
            _require_positive_duration(self.max_duration_s, "max_duration_s")
        if (
            self.min_duration_s is not None
            and self.max_duration_s is not None
            and self.min_duration_s > self.max_duration_s
        ):
            raise ValueError("min_duration_s must be <= max_duration_s")


@dataclass(frozen=True, kw_only=True)
class CoachingPreferences:
    """Explicit coaching preferences, distinct from goals or constraints."""

    conservative_progression: bool | None = None
    planning_detail: str | None = None

    def __post_init__(self) -> None:
        if self.conservative_progression is not None and not isinstance(
            self.conservative_progression, bool
        ):
            raise ValueError("conservative_progression must be a boolean or None")
        if self.planning_detail is not None and self.planning_detail not in _PLANNING_DETAIL_LEVELS:
            raise ValueError(
                "planning_detail must be one of "
                f"{sorted(_PLANNING_DETAIL_LEVELS)}, got {self.planning_detail!r}"
            )


@dataclass(frozen=True, kw_only=True)
class TrainingZone:
    """An effective-dated heart-rate, pace, or intensity zone band."""

    zone_type: str
    method: str
    unit: str
    lower_bound: float
    upper_bound: float
    source: str
    effective_date: date
    description: str | None = None

    def __post_init__(self) -> None:
        if self.zone_type not in _ZONE_TYPES:
            raise ValueError(
                f"zone_type must be one of {sorted(_ZONE_TYPES)}, got {self.zone_type!r}"
            )
        _require_text(self.method, "zone method")
        _require_text(self.unit, "zone unit")
        _require_date(self.effective_date, "zone effective_date")
        if self.source not in _ZONE_SOURCES:
            raise ValueError(
                f"zone source must be one of {sorted(_ZONE_SOURCES)}, got {self.source!r}"
            )
        lower = _require_number(self.lower_bound, "lower_bound")
        upper = _require_number(self.upper_bound, "upper_bound")
        if lower > upper:
            raise ValueError("zone lower_bound must be <= upper_bound")
        if self.zone_type in {"heart_rate", "pace"} and lower <= 0:
            raise ValueError("heart_rate/pace zone bounds must be positive")
        if self.zone_type == "intensity" and lower < 0:
            raise ValueError("intensity zone bounds must be non-negative")
        _require_optional_text(self.description, "zone description")


@dataclass(frozen=True, kw_only=True)
class HrvReference:
    """An explicit, effective-dated HRV reference band.

    ``measurement_type`` and ``reference_kind`` are required: the system
    never infers a type or synthesizes a band from observations.
    """

    source: str
    unit: str
    measurement_type: str
    reference_kind: str
    lower_bound: float
    upper_bound: float
    effective_date: date
    description: str | None = None

    def __post_init__(self) -> None:
        if self.source not in _ZONE_SOURCES:
            raise ValueError(
                f"hrv reference source must be one of {sorted(_ZONE_SOURCES)}, got {self.source!r}"
            )
        _require_text(self.unit, "hrv reference unit")
        if self.measurement_type not in _HRV_MEASUREMENT_TYPES:
            raise ValueError(
                "hrv reference measurement_type must be one of "
                f"{sorted(_HRV_MEASUREMENT_TYPES)}, got {self.measurement_type!r}"
            )
        if self.reference_kind not in _HRV_REFERENCE_KINDS:
            raise ValueError(
                "hrv reference reference_kind must be one of "
                f"{sorted(_HRV_REFERENCE_KINDS)}, got {self.reference_kind!r}"
            )
        _require_date(self.effective_date, "hrv reference effective_date")
        lower = _require_number(self.lower_bound, "lower_bound")
        upper = _require_number(self.upper_bound, "upper_bound")
        if lower <= 0 or upper <= 0:
            raise ValueError("hrv reference bounds must be positive")
        if lower > upper:
            raise ValueError("hrv reference lower_bound must be <= upper_bound")
        _require_optional_text(self.description, "hrv reference description")


@dataclass(frozen=True, kw_only=True)
class AthleteProfile:
    """The singleton athlete configuration.

    The profile starts empty with ``version=0``. Optional fields use
    ``None``/empty collections to mean unknown or unset; they are never
    seeded with invented athlete values.
    """

    id: int | None = None
    version: int = 0
    primary_sport: str | None = None
    secondary_sports: list[str] = field(default_factory=list)
    terrain_preferences: list[str] = field(default_factory=list)
    preferred_long_run_days: list[str] = field(default_factory=list)
    available_days: list[str] = field(default_factory=list)
    availability: list[AvailabilityWindow] = field(default_factory=list)
    strength_equipment: list[str] = field(default_factory=list)
    coaching_preferences: CoachingPreferences = field(default_factory=CoachingPreferences)
    zones: list[TrainingZone] = field(default_factory=list)
    hrv_references: list[HrvReference] = field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise TypeError("profile version must be an integer")
        if self.version < 0:
            raise ValueError("profile version must be non-negative")
        _require_optional_text(self.primary_sport, "primary_sport")
        _require_text_list(self.secondary_sports, "secondary_sports")
        _require_text_list(self.terrain_preferences, "terrain_preferences")
        _require_weekday_list(self.preferred_long_run_days, "preferred_long_run_days")
        _require_weekday_list(self.available_days, "available_days")
        for window in self.availability:
            if not isinstance(window, AvailabilityWindow):
                raise TypeError("availability must contain AvailabilityWindow values")
        _require_text_list(self.strength_equipment, "strength_equipment")
        if not isinstance(self.coaching_preferences, CoachingPreferences):
            raise TypeError("coaching_preferences must be a CoachingPreferences value")
        for zone in self.zones:
            if not isinstance(zone, TrainingZone):
                raise TypeError("zones must contain TrainingZone values")
        for reference in self.hrv_references:
            if not isinstance(reference, HrvReference):
                raise TypeError("hrv_references must contain HrvReference values")

    def effective_hrv_reference(
        self,
        as_of: date,
        *,
        measurement_type: str,
        unit: str,
        reference_kind: str = "nightly",
    ) -> HrvReference | None:
        """Return the latest compatible reference effective on ``as_of``.

        Compatibility is explicit: measurement type, unit and reference
        kind must all match. There is no fallback or inference.
        """
        selected: HrvReference | None = None
        selected_key: tuple[date, int] | None = None
        for index, reference in enumerate(self.hrv_references):
            if reference.effective_date > as_of:
                continue
            if (
                reference.measurement_type != measurement_type
                or reference.unit != unit
                or reference.reference_kind != reference_kind
            ):
                continue
            key = (reference.effective_date, index)
            if selected_key is None or key > selected_key:
                selected = reference
                selected_key = key
        return selected


@dataclass(frozen=True, kw_only=True)
class TrainingConstraint:
    """An explicit temporary training constraint with date bounds.

    Constraints are archived, never silently deleted. ``version`` backs
    optimistic-concurrency updates when the caller supplies it.
    """

    id: int | None = None
    constraint_type: str = "other"
    scope: str | None = None
    notes: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    archived_at: datetime | None = None
    version: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.constraint_type not in _CONSTRAINT_TYPES:
            raise ValueError(
                "constraint_type must be one of "
                f"{sorted(_CONSTRAINT_TYPES)}, got {self.constraint_type!r}"
            )
        _require_optional_text(self.scope, "constraint scope")
        _require_optional_text(self.notes, "constraint notes")
        _require_date(self.start_date, "constraint start_date")
        _require_date(self.end_date, "constraint end_date")
        start_date = self.start_date
        end_date = self.end_date
        assert start_date is not None and end_date is not None
        if start_date > end_date:
            raise ValueError("constraint start_date must be <= end_date")
        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise TypeError("constraint version must be an integer")
        if self.version < 0:
            raise ValueError("constraint version must be non-negative")
        for name in ("created_at", "updated_at", "archived_at"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, datetime):
                raise TypeError(f"{name} must be a datetime or None")

    def is_active_on(self, day: date) -> bool:
        """Return whether the constraint is unarchived and covers ``day``."""
        return (
            self.archived_at is None
            and self.start_date is not None
            and self.end_date is not None
            and self.start_date <= day <= self.end_date
        )
