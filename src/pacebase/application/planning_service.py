"""Planning service — application-layer use cases for goals, plans, and feelings.

Converts raw caller input into validated domain entities, orchestrates
the GPX parser, and delegates persistence to the repository. Domain
validation lives on the entities (see ``domain/entities.py``); this
service enforces additional rules specific to the planning workflow:

- GPX-supplied distance/ascent override caller-supplied values.
- Plan links to soft-deleted goals are rejected before persistence.
- Missing entities surface as ``NotFoundError``.
- Omitted feeling timestamps default to the athlete's configured IANA
  timezone current time.
- An optional injectable clock keeps tests deterministic.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from pacebase.analytics.goals import (
    GoalProgressResult,
    build_goal_progress,
    plan_goal_progress,
)
from pacebase.domain.entities import (
    AthleteProfile,
    AvailabilityWindow,
    CoachingPreferences,
    Goal,
    GpxRoute,
    HrvReference,
    PlanWeek,
    SubjectiveFeeling,
    TrainingConstraint,
    TrainingPlan,
    TrainingZone,
)
from pacebase.domain.errors import NotFoundError


def _repo_kwargs(func: Any, **kwargs: Any) -> dict[str, Any]:
    """Filter ``kwargs`` to only those the repository method accepts.

    Production ``SQLiteRepository`` methods accept ``limit`` / ``offset``
    (plus filters). The in-test ``FakePlanningRepository`` declares the
    narrower signatures the original code relied on. Forwarding the full
    kwargs unconditionally would break the narrow fakes; forwarding only
    what the callee declares keeps both shapes working without forcing
    every test fake to declare unused kwargs.
    """
    try:
        params = inspect.signature(func).parameters
    except TypeError, ValueError:
        return kwargs
    return {key: value for key, value in kwargs.items() if key in params}


class _PlanningRepository(Protocol):
    """Repository surface used by ``PlanningService``.

    Mirrors the methods on the production ``SQLiteRepository`` plus
    the minimal contracts the tests rely on. Anything defined here
    must be implemented by the production adapter.
    """

    # Goals
    async def save_goal(self, goal: Goal) -> Goal: ...
    async def get_goal(self, goal_id: int) -> Goal | None: ...
    async def list_goals(
        self,
        *,
        status: str | None = None,
        goal_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Goal]: ...
    async def soft_delete_goal(self, goal_id: int) -> None: ...
    async def goal_is_deleted(self, goal_id: int) -> bool: ...

    # Plan <-> Goal links
    async def set_plan_goal_links(self, plan_id: int, goal_ids: Sequence[int]) -> None: ...
    async def get_plan_goal_links(self, plan_id: int) -> list[int]: ...

    # Plans
    async def save_plan(self, plan: TrainingPlan) -> TrainingPlan: ...
    async def get_plan(self, plan_id: int) -> TrainingPlan | None: ...
    async def list_plans(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[TrainingPlan]: ...
    async def delete_plan(self, plan_id: int) -> None: ...
    async def replace_plan(
        self,
        *,
        plan_id: int,
        title: str,
        description: str | None,
        weeks: list[PlanWeek],
        goal_ids: list[int],
    ) -> TrainingPlan: ...

    # Athlete profile and temporary constraints
    async def get_athlete_profile(self) -> AthleteProfile | None: ...
    async def save_athlete_profile(
        self,
        profile: AthleteProfile,
        *,
        expected_version: int | None = None,
    ) -> AthleteProfile: ...
    async def get_training_constraint(self, constraint_id: int) -> TrainingConstraint | None: ...
    async def save_training_constraint(
        self,
        constraint: TrainingConstraint,
        *,
        expected_version: int | None = None,
    ) -> TrainingConstraint: ...
    async def archive_training_constraint(
        self,
        constraint_id: int,
        *,
        expected_version: int | None = None,
    ) -> TrainingConstraint: ...
    async def list_training_constraints(
        self,
        *,
        as_of: date,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[TrainingConstraint]: ...

    # Feelings
    async def save_feeling(
        self,
        feeling: SubjectiveFeeling,
        *,
        idempotency_key: str | None = None,
        request_fingerprint: str | None = None,
    ) -> SubjectiveFeeling: ...
    async def get_feeling(self, feeling_id: int) -> SubjectiveFeeling | None: ...
    async def list_feelings(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SubjectiveFeeling]: ...
    async def delete_feeling(self, feeling_id: int) -> None: ...


class _GpxParserPort(Protocol):
    """The GPX parser port (safe XML → ``GpxRoute``)."""

    def parse(self, raw_xml: str) -> GpxRoute: ...


class _Clock(Protocol):
    """Injectable clock — returns timezone-aware datetimes."""

    def now(self, tz: ZoneInfo | None = None) -> datetime: ...


class _ProgressSummarySource(Protocol):
    """Read-side source for exact athlete-local period summaries."""

    async def period_training_summary(self, *, start: date, end: date) -> Any: ...

    async def period_activities(self, *, start: date, end: date) -> Sequence[Any]: ...


@dataclass(frozen=True)
class SystemClock:
    """Default clock — wraps ``datetime.now`` with optional tz."""

    def now(self, tz: ZoneInfo | None = None) -> datetime:
        now = datetime.now(tz=tz)
        if now.tzinfo is None:
            from datetime import UTC

            now = now.replace(tzinfo=UTC)
        return now


_PROFILE_PATCH_KEYS = frozenset(
    {
        "primary_sport",
        "secondary_sports",
        "terrain_preferences",
        "preferred_long_run_days",
        "available_days",
        "availability",
        "strength_equipment",
        "coaching_preferences",
        "zones",
        "hrv_references",
    }
)
_COACHING_PATCH_KEYS = frozenset({"conservative_progression", "planning_detail"})
_GOAL_PATCH_KEYS = frozenset(
    {
        "event",
        "target_date",
        "distance_m",
        "ascent_m",
        "status",
        "gpx_xml",
        "goal_type",
        "priority",
        "effective_start",
        "notes",
        "category",
        "terrain",
        "target_time_s",
        "completion_objective",
        "event_url",
        "metric",
        "unit",
        "period",
        "target_min",
        "target_max",
    }
)
_AVAILABILITY_KEYS = frozenset({"day", "min_duration_s", "max_duration_s"})
_ZONE_KEYS = frozenset(
    {
        "zone_type",
        "method",
        "unit",
        "lower_bound",
        "upper_bound",
        "source",
        "effective_date",
        "description",
    }
)
_HRV_REFERENCE_KEYS = frozenset(
    {
        "source",
        "unit",
        "measurement_type",
        "reference_kind",
        "lower_bound",
        "upper_bound",
        "effective_date",
        "description",
    }
)
_CONSTRAINT_PATCH_KEYS = frozenset({"constraint_type", "scope", "notes", "start_date", "end_date"})
_FEELING_RATING_FIELDS = ("energy", "sleep_quality", "soreness", "stress", "motivation")
_FEELING_PATCH_KEYS = frozenset({*_FEELING_RATING_FIELDS, "note", "timestamp"})


def _normalise_feeling_timestamp(timestamp: datetime) -> datetime:
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=UTC)
    return timestamp


def _canonical_feeling_timestamp(timestamp: datetime | None) -> str | None:
    if timestamp is None:
        return None
    return _normalise_feeling_timestamp(timestamp).astimezone(UTC).isoformat()


def _feeling_request_fingerprint(
    *,
    energy: int | None,
    sleep_quality: int | None,
    soreness: int | None,
    stress: int | None,
    motivation: int | None,
    note: str | None,
    timestamp: datetime | None,
) -> str:
    """Hash the request shape, not the resolved clock time.

    An omitted timestamp stays ``None`` in the fingerprint so retrying the
    same request after a timeout matches even though the effective
    timestamp would otherwise differ.
    """
    payload = {
        "energy": energy,
        "sleep_quality": sleep_quality,
        "soreness": soreness,
        "stress": stress,
        "motivation": motivation,
        "note": note,
        "timestamp": _canonical_feeling_timestamp(timestamp),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _feeling_rating(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer in 1..5, got {value!r}")
    if not (1 <= value <= 5):
        raise ValueError(f"{field_name} must be in 1..5, got {value}")
    return value


def _feeling_patch_note(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"note must be a string, got {value!r}")
    if not value.strip():
        raise ValueError("note must be non-blank; use null to clear it")
    return value


def _feeling_patch_timestamp(value: object) -> datetime:
    if isinstance(value, datetime):
        return _normalise_feeling_timestamp(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"invalid timestamp: {value!r}") from exc
        return _normalise_feeling_timestamp(parsed)
    raise ValueError(f"timestamp must be an ISO-8601 datetime, got {value!r}")


def _patch_mapping(value: object, field_name: str, allowed: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{field_name} must be an object, got {value!r}")
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(
            f"{field_name} contains unknown field(s): {sorted(unknown)}; allowed: {sorted(allowed)}"
        )
    return value


def _patch_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")
    return value


def _patch_optional_text(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _patch_text(value, field_name)


def _patch_text_list(value: object, field_name: str) -> list[str]:
    if not isinstance(value, list):
        raise TypeError(f"{field_name} must be a list of strings, got {value!r}")
    return [_patch_text(item, f"{field_name} item") for item in value]


def _patch_weekday_list(value: object, field_name: str) -> list[str]:
    items = _patch_text_list(value, field_name)
    weekdays = {
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    }
    for item in items:
        if item not in weekdays:
            raise ValueError(f"{field_name} item must be one of {sorted(weekdays)}, got {item!r}")
    if len(items) != len(set(items)):
        raise ValueError(f"{field_name} must not contain duplicates")
    return items


def _patch_date(value: object, field_name: str) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"invalid {field_name}: {value!r}") from exc
    raise ValueError(f"{field_name} must be a YYYY-MM-DD date, got {value!r}")


def _patch_number(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{field_name} must be a number, got {value!r}")
    return float(value)


def _patch_positive_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer, got {value!r}")
    return value


def _validate_performance_goal(goal: Goal) -> None:
    """Validate the explicit whole-activity benchmark on a new write.

    Kept out of ``Goal.__post_init__`` so legacy performance rows that were
    saved before the benchmark contract remain readable; only new writes and
    benchmark-field patches are required to supply the complete definition.
    """
    if goal.goal_type != "performance":
        return
    if goal.distance_m is None or goal.distance_m <= 0:
        raise ValueError("performance goals require a positive distance_m benchmark")
    if goal.category is None:
        raise ValueError("performance goals require an explicit category")
    if goal.target_time_s is None:
        raise ValueError("performance goals require target_time_s")
    if goal.period is None:
        raise ValueError("performance goals require a period")
    if goal.period == "once" and goal.effective_start is None:
        raise ValueError("one-off performance goals require effective_start")


def _coerce_availability(value: object) -> AvailabilityWindow:
    item = _patch_mapping(value, "availability item", _AVAILABILITY_KEYS)
    if "day" not in item:
        raise ValueError("availability item requires day")
    min_duration = item.get("min_duration_s")
    max_duration = item.get("max_duration_s")
    return AvailabilityWindow(
        day=_patch_text(item["day"], "availability day"),
        min_duration_s=(
            None if min_duration is None else _patch_positive_int(min_duration, "min_duration_s")
        ),
        max_duration_s=(
            None if max_duration is None else _patch_positive_int(max_duration, "max_duration_s")
        ),
    )


def _coerce_zone(value: object) -> TrainingZone:
    if isinstance(value, TrainingZone):
        return value
    item = _patch_mapping(value, "zone", _ZONE_KEYS)
    missing = {
        "zone_type",
        "method",
        "unit",
        "lower_bound",
        "upper_bound",
        "source",
        "effective_date",
    } - set(item)
    if missing:
        raise ValueError(f"zone requires field(s): {sorted(missing)}")
    return TrainingZone(
        zone_type=_patch_text(item["zone_type"], "zone_type"),
        method=_patch_text(item["method"], "zone method"),
        unit=_patch_text(item["unit"], "zone unit"),
        lower_bound=_patch_number(item["lower_bound"], "lower_bound"),
        upper_bound=_patch_number(item["upper_bound"], "upper_bound"),
        source=_patch_text(item["source"], "zone source"),
        effective_date=_patch_date(item["effective_date"], "zone effective_date"),
        description=_patch_optional_text(item.get("description"), "zone description"),
    )


def _coerce_hrv_reference(value: object) -> HrvReference:
    if isinstance(value, HrvReference):
        return value
    item = _patch_mapping(value, "hrv reference", _HRV_REFERENCE_KEYS)
    missing = {
        "source",
        "unit",
        "measurement_type",
        "reference_kind",
        "lower_bound",
        "upper_bound",
        "effective_date",
    } - set(item)
    if missing:
        raise ValueError(f"hrv reference requires field(s): {sorted(missing)}")
    return HrvReference(
        source=_patch_text(item["source"], "hrv reference source"),
        unit=_patch_text(item["unit"], "hrv reference unit"),
        measurement_type=_patch_text(item["measurement_type"], "hrv reference measurement_type"),
        reference_kind=_patch_text(item["reference_kind"], "hrv reference reference_kind"),
        lower_bound=_patch_number(item["lower_bound"], "lower_bound"),
        upper_bound=_patch_number(item["upper_bound"], "upper_bound"),
        effective_date=_patch_date(item["effective_date"], "hrv reference effective_date"),
        description=_patch_optional_text(item.get("description"), "hrv reference description"),
    )


def _coerce_coaching_preferences(
    value: object, current: CoachingPreferences
) -> CoachingPreferences:
    if value is None:
        return CoachingPreferences()
    item = _patch_mapping(value, "coaching_preferences", _COACHING_PATCH_KEYS)
    conservative = current.conservative_progression
    planning_detail = current.planning_detail
    if "conservative_progression" in item:
        raw = item["conservative_progression"]
        if raw is None:
            conservative = None
        elif isinstance(raw, bool):
            conservative = raw
        else:
            raise ValueError("conservative_progression must be a boolean or None")
    if "planning_detail" in item:
        raw_detail = item["planning_detail"]
        planning_detail = None if raw_detail is None else _patch_text(raw_detail, "planning_detail")
    return CoachingPreferences(
        conservative_progression=conservative,
        planning_detail=planning_detail,
    )


def _apply_profile_patch(current: AthleteProfile, patch: Mapping[str, Any]) -> AthleteProfile:
    item = _patch_mapping(patch, "patch", _PROFILE_PATCH_KEYS)
    if not item:
        raise ValueError("patch must contain at least one field")

    primary_sport = current.primary_sport
    if "primary_sport" in item:
        primary_sport = _patch_optional_text(item["primary_sport"], "primary_sport")

    def _list_field(key: str, current_value: list[str]) -> list[str]:
        if key not in item:
            return current_value
        if item[key] is None:
            return []
        return _patch_text_list(item[key], key)

    def _weekday_field(key: str, current_value: list[str]) -> list[str]:
        if key not in item:
            return current_value
        if item[key] is None:
            return []
        return _patch_weekday_list(item[key], key)

    availability = current.availability
    if "availability" in item:
        raw_availability = item["availability"]
        if raw_availability is None:
            availability = []
        elif isinstance(raw_availability, list):
            availability = [_coerce_availability(entry) for entry in raw_availability]
        else:
            raise ValueError("availability must be a list or null")

    coaching = current.coaching_preferences
    if "coaching_preferences" in item:
        coaching = _coerce_coaching_preferences(item["coaching_preferences"], coaching)

    zones = current.zones
    if "zones" in item:
        raw_zones = item["zones"]
        if raw_zones is None:
            zones = []
        elif isinstance(raw_zones, list):
            zones = [_coerce_zone(entry) for entry in raw_zones]
        else:
            raise ValueError("zones must be a list or null")

    hrv_references = current.hrv_references
    if "hrv_references" in item:
        raw_refs = item["hrv_references"]
        if raw_refs is None:
            hrv_references = []
        elif isinstance(raw_refs, list):
            hrv_references = [_coerce_hrv_reference(entry) for entry in raw_refs]
        else:
            raise ValueError("hrv_references must be a list or null")

    return AthleteProfile(
        id=current.id,
        version=current.version,
        primary_sport=primary_sport,
        secondary_sports=_list_field("secondary_sports", current.secondary_sports),
        terrain_preferences=_list_field("terrain_preferences", current.terrain_preferences),
        preferred_long_run_days=_weekday_field(
            "preferred_long_run_days", current.preferred_long_run_days
        ),
        available_days=_weekday_field("available_days", current.available_days),
        availability=availability,
        strength_equipment=_list_field("strength_equipment", current.strength_equipment),
        coaching_preferences=coaching,
        zones=zones,
        hrv_references=hrv_references,
        created_at=current.created_at,
        updated_at=current.updated_at,
    )


def _apply_constraint_patch(
    current: TrainingConstraint, patch: Mapping[str, Any]
) -> TrainingConstraint:
    item = _patch_mapping(patch, "patch", _CONSTRAINT_PATCH_KEYS)
    if not item:
        raise ValueError("patch must contain at least one field")

    constraint_type = current.constraint_type
    if "constraint_type" in item:
        constraint_type = _patch_text(item["constraint_type"], "constraint_type")
    scope = current.scope
    if "scope" in item:
        scope = _patch_optional_text(item["scope"], "scope")
    notes = current.notes
    if "notes" in item:
        notes = _patch_optional_text(item["notes"], "notes")
    start_date = current.start_date
    if "start_date" in item:
        start_date = _patch_date(item["start_date"], "start_date")
    end_date = current.end_date
    if "end_date" in item:
        end_date = _patch_date(item["end_date"], "end_date")

    return TrainingConstraint(
        id=current.id,
        constraint_type=constraint_type,
        scope=scope,
        notes=notes,
        start_date=start_date,
        end_date=end_date,
        archived_at=current.archived_at,
        version=current.version,
        created_at=current.created_at,
        updated_at=current.updated_at,
    )


class PlanningService:
    """Application service for goals, plans, and feelings."""

    def __init__(
        self,
        *,
        repository: _PlanningRepository,
        gpx_parser: _GpxParserPort,
        tz: ZoneInfo,
        clock: _Clock | None = None,
        progress_source: _ProgressSummarySource | None = None,
    ) -> None:
        self._repository = repository
        self._gpx_parser = gpx_parser
        self._tz = tz
        self._clock: _Clock = clock or SystemClock()
        self._progress_source = progress_source

    # ------------------------------------------------------------------
    # Goals
    # ------------------------------------------------------------------

    async def create_goal(
        self,
        *,
        event: str,
        target_date: date | None,
        distance_m: float | None,
        ascent_m: float | None,
        status: str,
        gpx_xml: str | None,
        goal_type: str = "race",
        priority: str | None = None,
        effective_start: date | None = None,
        notes: str | None = None,
        category: str | None = None,
        terrain: str | None = None,
        target_time_s: int | None = None,
        completion_objective: str | None = None,
        event_url: str | None = None,
        metric: str | None = None,
        unit: str | None = None,
        period: str | None = None,
        target_min: float | None = None,
        target_max: float | None = None,
    ) -> Goal:
        """Create a goal, legacy race-only or typed.

        Legacy race callers keep the original keyword surface and default
        ``goal_type='race'``. GPX-parsed distance overrides the caller;
        parsed ascent only overrides when present (``None`` means GPX had
        no elevation data — caller value is preserved).
        """
        route: GpxRoute | None = None
        if gpx_xml is not None:
            route = self._gpx_parser.parse(gpx_xml)
        # A zero-length GPX is not a usable distance measurement for typed
        # non-race goals. Legacy race goals keep the historical unconditional
        # GPX override.
        effective_distance: float | None
        if (
            route is not None
            and route.distance_m is not None
            and (route.distance_m > 0 or goal_type == "race")
        ):
            effective_distance = route.distance_m
        else:
            effective_distance = distance_m
        if route is not None and route.ascent_m is not None:
            effective_ascent: float | None = route.ascent_m
        else:
            effective_ascent = ascent_m
        now = self._clock.now(self._tz)
        goal = Goal(
            event=event,
            target_date=target_date,
            distance_m=effective_distance,
            ascent_m=effective_ascent,
            status=status,
            gpx_xml=gpx_xml,
            route=route,
            created_at=now,
            updated_at=now,
            goal_type=goal_type,
            priority=priority,
            effective_start=effective_start,
            notes=_patch_optional_text(notes, "notes"),
            category=category,
            terrain=_patch_optional_text(terrain, "terrain"),
            target_time_s=target_time_s,
            completion_objective=_patch_optional_text(completion_objective, "completion_objective"),
            event_url=_patch_optional_text(event_url, "event_url"),
            metric=metric,
            unit=unit,
            period=period,
            target_min=target_min,
            target_max=target_max,
        )
        _validate_performance_goal(goal)
        return await self._repository.save_goal(goal)

    async def update_goal(
        self,
        goal_id: int,
        *,
        event: str | None = None,
        target_date: date | None = None,
        distance_m: float | None = None,
        ascent_m: float | None = None,
        status: str | None = None,
        gpx_xml: str | None = None,
    ) -> Goal:
        """Update legacy race fields on an existing goal.

        Missing goals surface as ``NotFoundError``. Typed goal fields are
        copied unchanged, so a race-only patch can never erase a typed
        volume/consistency goal's metric, period or target range.
        """
        existing = await self._require_goal(goal_id)
        route: GpxRoute | None
        new_distance: float | None
        new_ascent: float | None
        if gpx_xml is not None:
            route = self._gpx_parser.parse(gpx_xml)
            new_distance = route.distance_m
            if route.ascent_m is not None:
                new_ascent = route.ascent_m
            else:
                new_ascent = existing.ascent_m if ascent_m is None else ascent_m
        else:
            route = existing.route
            new_distance = existing.distance_m if distance_m is None else distance_m
            new_ascent = existing.ascent_m if ascent_m is None else ascent_m
        updated = replace(
            existing,
            event=existing.event if event is None else event,
            target_date=existing.target_date if target_date is None else target_date,
            distance_m=new_distance,
            ascent_m=new_ascent,
            status=existing.status if status is None else status,
            gpx_xml=existing.gpx_xml if gpx_xml is None else gpx_xml,
            route=route,
            updated_at=self._clock.now(self._tz),
        )
        return await self._repository.save_goal(updated)

    async def update_goal_typed(
        self,
        goal_id: int,
        *,
        patch: Mapping[str, Any],
    ) -> Goal:
        """Apply a typed goal patch with explicit null clears.

        Omitted keys keep their value; a present ``None`` clears an
        optional field. Unknown keys, invalid metrics/units and target
        ranges are rejected before persistence.
        """
        existing = await self._require_goal(goal_id)
        item = _patch_mapping(patch, "patch", _GOAL_PATCH_KEYS)
        if not item:
            raise ValueError("patch must contain at least one field")

        changes: dict[str, Any] = {}
        for key in (
            "goal_type",
            "status",
            "event",
            "priority",
            "notes",
            "category",
            "terrain",
            "completion_objective",
            "event_url",
            "metric",
            "unit",
            "period",
        ):
            if key not in item:
                continue
            raw = item[key]
            if key in {"event", "goal_type", "status"}:
                changes[key] = _patch_text(raw, key)
            else:
                changes[key] = _patch_optional_text(raw, key)

        if "target_date" in item:
            raw_date = item["target_date"]
            changes["target_date"] = (
                None if raw_date is None else _patch_date(raw_date, "target_date")
            )
        if "effective_start" in item:
            raw_start = item["effective_start"]
            changes["effective_start"] = (
                None if raw_start is None else _patch_date(raw_start, "effective_start")
            )
        for key in ("distance_m", "ascent_m", "target_min", "target_max"):
            if key in item:
                raw_number = item[key]
                changes[key] = None if raw_number is None else _patch_number(raw_number, key)
        if "target_time_s" in item:
            raw_duration = item["target_time_s"]
            changes["target_time_s"] = (
                None if raw_duration is None else _patch_positive_int(raw_duration, "target_time_s")
            )

        if "gpx_xml" in item:
            raw_gpx = item["gpx_xml"]
            if raw_gpx is None:
                changes["gpx_xml"] = None
                changes["route"] = None
            else:
                parsed = self._gpx_parser.parse(_patch_text(raw_gpx, "gpx_xml"))
                changes["gpx_xml"] = raw_gpx
                changes["route"] = parsed
                # Zero-length GPX is not a usable typed distance; preserve the
                # existing distance instead of erasing a real benchmark.
                if parsed.distance_m is not None and parsed.distance_m > 0:
                    changes["distance_m"] = parsed.distance_m
                if parsed.ascent_m is not None:
                    changes["ascent_m"] = parsed.ascent_m

        updated = replace(existing, **changes, updated_at=self._clock.now(self._tz))
        if "goal_type" in item or any(
            key in item
            for key in (
                "distance_m",
                "category",
                "target_time_s",
                "period",
                "effective_start",
            )
        ):
            _validate_performance_goal(updated)
        return await self._repository.save_goal(updated)

    async def delete_goal(self, goal_id: int) -> Goal:
        """Soft-delete a goal. Returns it for caller confirmation."""
        existing = await self._require_goal(goal_id)
        await self._repository.soft_delete_goal(goal_id)
        now = self._clock.now(self._tz)
        return replace(existing, deleted_at=now, updated_at=now)

    async def get_goal(self, goal_id: int, *, include_route: bool = False) -> Goal:
        """Fetch a goal. Returns ``NotFoundError`` when missing."""
        return await self._require_goal(goal_id)

    async def list_goals(
        self,
        *,
        status: str | None = None,
        goal_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Goal]:
        """List active (non-soft-deleted) goals with bounded pagination.

        ``limit`` and ``offset`` are forwarded to the repository SQL so
        pagination happens at the database layer; no in-memory slice.
        ``offset`` must be non-negative; ``limit`` must be positive and
        within the repository-defined bounded range.
        """
        if offset < 0:
            raise ValueError(f"offset must be non-negative, got {offset}")
        kwargs = _repo_kwargs(
            self._repository.list_goals,
            status=status,
            goal_type=goal_type,
            limit=limit,
            offset=offset,
        )
        return list(await self._repository.list_goals(**kwargs))

    async def get_goal_progress(
        self,
        goal_id: int,
        *,
        as_of: date | None = None,
        period_start: date | None = None,
    ) -> GoalProgressResult:
        """Return deterministic progress for one athlete-local period.

        Recurring goals use Monday–Sunday weeks or calendar months. Open
        one-off periods report elapsed days and unknown remaining days;
        they are never marked failed. Unknown or partial source coverage
        stays visible and suppresses a target verdict.
        """
        goal = await self._require_goal(goal_id)
        effective_as_of = as_of or self._clock.now(self._tz).date()
        plan = plan_goal_progress(
            goal,
            as_of=effective_as_of,
            period_start=period_start,
        )
        summary = None
        activities = None
        window = plan.window
        if window is not None and window.data_end is not None and self._progress_source is not None:
            result = await self._progress_source.period_training_summary(
                start=window.start,
                end=window.data_end,
            )
            summary = getattr(result, "summary", None)
            if goal.goal_type == "performance":
                activities = await self._progress_source.period_activities(
                    start=window.start,
                    end=window.data_end,
                )
        return build_goal_progress(
            goal,
            as_of=effective_as_of,
            plan=plan,
            summary=summary,
            timezone_name=self._timezone_name(),
            activities=activities,
        )

    # ------------------------------------------------------------------
    # Plans
    # ------------------------------------------------------------------

    async def create_training_plan(
        self,
        *,
        title: str,
        weeks: list[PlanWeek],
        description: str | None = None,
        goal_ids: Sequence[int] = (),
    ) -> TrainingPlan:
        """Create a training plan. Links to soft-deleted goals are rejected."""
        await self._verify_goal_links(goal_ids)
        now = self._clock.now(self._tz)
        plan = TrainingPlan(
            title=title,
            description=description,
            weeks=list(weeks),
            goal_ids=list(goal_ids),
            created_at=now,
            updated_at=now,
        )
        saved = await self._repository.save_plan(plan)
        assert saved.id is not None
        await self._repository.set_plan_goal_links(saved.id, list(goal_ids))
        return TrainingPlan(
            id=saved.id,
            title=saved.title,
            description=saved.description,
            weeks=saved.weeks,
            goal_ids=list(goal_ids),
            created_at=saved.created_at,
            updated_at=saved.updated_at,
        )

    async def update_training_plan(
        self,
        *,
        plan_id: int,
        title: str,
        weeks: list[PlanWeek],
        description: str | None = None,
        goal_ids: Sequence[int] = (),
    ) -> TrainingPlan:
        """Atomically replace a plan's nested structure."""
        existing = await self._require_plan(plan_id)
        await self._verify_goal_links(goal_ids)
        replacement = TrainingPlan(
            id=existing.id,
            title=title,
            description=description,
            weeks=list(weeks),
            goal_ids=list(goal_ids),
            created_at=existing.created_at,
            updated_at=self._clock.now(self._tz),
        )
        saved = await self._repository.save_plan(replacement)
        assert saved.id is not None
        await self._repository.set_plan_goal_links(saved.id, list(goal_ids))
        return TrainingPlan(
            id=saved.id,
            title=saved.title,
            description=saved.description,
            weeks=saved.weeks,
            goal_ids=list(goal_ids),
            created_at=saved.created_at,
            updated_at=saved.updated_at,
        )

    async def delete_training_plan(self, plan_id: int) -> None:
        """Hard-delete a training plan."""
        await self._require_plan(plan_id)
        await self._repository.delete_plan(plan_id)

    async def get_training_plan(self, plan_id: int) -> TrainingPlan:
        """Fetch a training plan. Returns ``NotFoundError`` when missing."""
        return await self._require_plan(plan_id)

    async def list_training_plans(self, *, limit: int = 50, offset: int = 0) -> list[TrainingPlan]:
        """List all training plans with bounded pagination.

        ``limit`` and ``offset`` are forwarded to the repository SQL so
        pagination happens at the database layer; no in-memory slice.
        ``offset`` must be non-negative.
        """
        if offset < 0:
            raise ValueError(f"offset must be non-negative, got {offset}")
        kwargs = _repo_kwargs(self._repository.list_plans, limit=limit, offset=offset)
        return list(await self._repository.list_plans(**kwargs))

    # ------------------------------------------------------------------
    # Feelings
    # ------------------------------------------------------------------

    async def record_subjective_feeling(
        self,
        *,
        energy: int | None = None,
        sleep_quality: int | None = None,
        soreness: int | None = None,
        stress: int | None = None,
        motivation: int | None = None,
        note: str | None = None,
        timestamp: datetime | None = None,
        idempotency_key: str | None = None,
    ) -> SubjectiveFeeling:
        """Record full or partial feedback.

        Omitted timestamp uses athlete-zone now. Omitted ratings stay
        unknown. At least one rating or a non-blank note is required.
        Supplying ``idempotency_key`` makes retries return the original
        row (and timestamp) instead of inserting a duplicate.
        """
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str) or not idempotency_key.strip()
        ):
            raise ValueError("idempotency_key must be a non-blank string")
        fingerprint = _feeling_request_fingerprint(
            energy=energy,
            sleep_quality=sleep_quality,
            soreness=soreness,
            stress=stress,
            motivation=motivation,
            note=note,
            timestamp=timestamp,
        )
        effective_ts = self._clock.now(self._tz) if timestamp is None else timestamp
        effective_ts = _normalise_feeling_timestamp(effective_ts)
        now = self._clock.now(self._tz)
        feeling = SubjectiveFeeling(
            timestamp=effective_ts,
            energy=energy,
            sleep_quality=sleep_quality,
            soreness=soreness,
            stress=stress,
            motivation=motivation,
            note=note,
            created_at=now,
            updated_at=now,
        )
        if idempotency_key is None:
            return await self._repository.save_feeling(feeling)
        kwargs = _repo_kwargs(
            self._repository.save_feeling,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
        )
        return await self._repository.save_feeling(feeling, **kwargs)

    async def update_subjective_feeling(
        self,
        feeling_id: int,
        *,
        energy: int | None = None,
        sleep_quality: int | None = None,
        soreness: int | None = None,
        stress: int | None = None,
        motivation: int | None = None,
        note: str | None = None,
        timestamp: datetime | None = None,
    ) -> SubjectiveFeeling:
        """Update an existing feeling. Missing -> ``NotFoundError``."""
        existing = await self._require_feeling(feeling_id)
        if timestamp is None:
            new_ts = existing.timestamp
        else:
            new_ts = timestamp
            if new_ts.tzinfo is None:
                from datetime import UTC

                new_ts = new_ts.replace(tzinfo=UTC)
        updated = SubjectiveFeeling(
            id=existing.id,
            timestamp=new_ts,
            energy=existing.energy if energy is None else energy,
            sleep_quality=existing.sleep_quality if sleep_quality is None else sleep_quality,
            soreness=existing.soreness if soreness is None else soreness,
            stress=existing.stress if stress is None else stress,
            motivation=existing.motivation if motivation is None else motivation,
            note=existing.note if note is None else note,
            created_at=existing.created_at,
            updated_at=self._clock.now(self._tz),
        )
        return await self._repository.save_feeling(updated)

    async def update_subjective_feeling_patch(
        self,
        feeling_id: int,
        *,
        patch: Mapping[str, Any],
    ) -> SubjectiveFeeling:
        """Patch a feeling with explicit null clears.

        Omitted keys keep their current value. A present ``None`` clears a
        rating or note; the timestamp cannot be cleared. The result must
        still contain at least one rating or non-blank note.
        """
        existing = await self._require_feeling(feeling_id)
        fields = _patch_mapping(patch, "patch", _FEELING_PATCH_KEYS)
        ratings = {name: getattr(existing, name) for name in _FEELING_RATING_FIELDS}
        note = existing.note
        timestamp = existing.timestamp
        for name, value in fields.items():
            if name in _FEELING_RATING_FIELDS:
                ratings[name] = _feeling_rating(value, name)
            elif name == "note":
                note = _feeling_patch_note(value)
            else:
                if value is None:
                    raise ValueError("timestamp cannot be cleared")
                timestamp = _feeling_patch_timestamp(value)
        updated = SubjectiveFeeling(
            id=existing.id,
            timestamp=timestamp,
            energy=ratings["energy"],
            sleep_quality=ratings["sleep_quality"],
            soreness=ratings["soreness"],
            stress=ratings["stress"],
            motivation=ratings["motivation"],
            note=note,
            created_at=existing.created_at,
            updated_at=self._clock.now(self._tz),
        )
        return await self._repository.save_feeling(updated)

    async def delete_subjective_feeling(self, feeling_id: int) -> None:
        """Hard-delete a feeling."""
        await self._require_feeling(feeling_id)
        await self._repository.delete_feeling(feeling_id)

    async def get_subjective_feeling(self, feeling_id: int) -> SubjectiveFeeling:
        """Fetch a feeling. Returns ``NotFoundError`` when missing."""
        return await self._require_feeling(feeling_id)

    async def list_subjective_feelings(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SubjectiveFeeling]:
        """List feelings within an optional time window with bounded pagination.

        ``limit`` and ``offset`` are forwarded to the repository SQL so
        pagination happens at the database layer; no in-memory slice.
        ``offset`` must be non-negative.
        """
        if offset < 0:
            raise ValueError(f"offset must be non-negative, got {offset}")
        kwargs = _repo_kwargs(
            self._repository.list_feelings,
            start=start,
            end=end,
            limit=limit,
            offset=offset,
        )
        return list(await self._repository.list_feelings(**kwargs))

    # ------------------------------------------------------------------
    # Athlete profile and temporary constraints
    # ------------------------------------------------------------------

    async def get_athlete_profile(self) -> AthleteProfile:
        """Return the singleton athlete profile, which starts empty."""
        profile = await self._repository.get_athlete_profile()
        if profile is None:
            raise NotFoundError("athlete profile not found")
        return profile

    async def update_athlete_profile(
        self,
        *,
        patch: Mapping[str, Any],
        expected_version: int | None = None,
    ) -> AthleteProfile:
        """Apply a typed partial patch with explicit null clears.

        Omitted keys keep their current value. A present ``None`` clears
        an optional field (or empties a list/object). Unknown keys and
        incompatible types are rejected before persistence.
        """
        current = await self.get_athlete_profile()
        updated = _apply_profile_patch(current, patch)
        return await self._repository.save_athlete_profile(
            updated, expected_version=expected_version
        )

    async def create_training_constraint(
        self,
        *,
        constraint_type: str,
        start_date: date,
        end_date: date,
        scope: str | None = None,
        notes: str | None = None,
    ) -> TrainingConstraint:
        """Create an explicit temporary constraint with athlete-local dates."""
        now = self._clock.now(self._tz)
        constraint = TrainingConstraint(
            constraint_type=constraint_type,
            scope=scope,
            notes=notes,
            start_date=start_date,
            end_date=end_date,
            version=0,
            created_at=now,
            updated_at=now,
        )
        return await self._repository.save_training_constraint(constraint)

    async def list_training_constraints(
        self,
        *,
        as_of: date | None = None,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[TrainingConstraint]:
        """List constraints covering an athlete-local day.

        ``as_of`` defaults to the current date in the configured IANA
        timezone. Archived constraints are hidden unless requested.
        """
        if offset < 0:
            raise ValueError(f"offset must be non-negative, got {offset}")
        if limit <= 0:
            raise ValueError(f"limit must be positive, got {limit}")
        effective_day = as_of or self._clock.now(self._tz).date()
        return list(
            await self._repository.list_training_constraints(
                as_of=effective_day,
                include_archived=include_archived,
                limit=limit,
                offset=offset,
            )
        )

    async def update_training_constraint(
        self,
        constraint_id: int,
        *,
        patch: Mapping[str, Any],
        expected_version: int | None = None,
    ) -> TrainingConstraint:
        """Apply a typed constraint patch. Archived constraints are immutable."""
        existing = await self._repository.get_training_constraint(constraint_id)
        if existing is None:
            raise NotFoundError(f"training constraint id={constraint_id} not found")
        if existing.archived_at is not None:
            raise ValueError(f"training constraint id={constraint_id} is archived")
        updated = _apply_constraint_patch(existing, patch)
        return await self._repository.save_training_constraint(
            updated, expected_version=expected_version
        )

    async def archive_training_constraint(
        self,
        constraint_id: int,
        *,
        expected_version: int | None = None,
    ) -> TrainingConstraint:
        """Archive a constraint without deleting it."""
        existing = await self._repository.get_training_constraint(constraint_id)
        if existing is None:
            raise NotFoundError(f"training constraint id={constraint_id} not found")
        return await self._repository.archive_training_constraint(
            constraint_id, expected_version=expected_version
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _require_goal(self, goal_id: int) -> Goal:
        goal = await self._repository.get_goal(goal_id)
        if goal is None:
            raise NotFoundError(f"goal id={goal_id} not found")
        return goal

    async def _require_plan(self, plan_id: int) -> TrainingPlan:
        plan = await self._repository.get_plan(plan_id)
        if plan is None:
            raise NotFoundError(f"plan id={plan_id} not found")
        return plan

    async def _require_feeling(self, feeling_id: int) -> SubjectiveFeeling:
        feeling = await self._repository.get_feeling(feeling_id)
        if feeling is None:
            raise NotFoundError(f"feeling id={feeling_id} not found")
        return feeling

    def _timezone_name(self) -> str:
        key = getattr(self._tz, "key", None)
        return key if isinstance(key, str) else str(self._tz)

    async def _verify_goal_links(self, goal_ids: Sequence[int]) -> None:
        """Reject links to soft-deleted or missing goals."""
        for gid in goal_ids:
            if await self._repository.goal_is_deleted(gid):
                raise ValueError(f"cannot link to deleted goal id={gid}")
            goal = await self._repository.get_goal(gid)
            if goal is None:
                raise ValueError(f"goal id={gid} not found")
