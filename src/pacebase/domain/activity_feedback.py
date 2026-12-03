"""Locally authored activity feedback — domain entity and validation.

Feedback is authored by the athlete or a client, never derived from provider
data. It is linked to a stable activity identity ``(source, external_id)``
rather than an internal row id, so reimports cannot detach it. It may
optionally reference a planned workout, and it may explicitly describe an
untracked planned workout (for example a strength session with no recording)
without claiming that a recorded activity exists.

Only local observations are modelled: session RPE on the 0–10 scale, perceived
difficulty and enjoyment on documented 1–5 scales, discomfort notes, and
free-form comments. All are optional, but at least one meaningful observation is
required — omitted values stay ``None`` and are never invented. Provider-reported
exertion is stored on the activity and is never read into or overwritten by
this record; the read model exposes it alongside.

RPE anchors (documented, not enforced): 0 = no exertion at rest, 1–2 = very
light, 3–4 = light/conversational, 5–6 = moderate, 7–8 = hard, 9 = very hard,
10 = maximal. Whole numbers only in this first implementation. Perceived
difficulty and enjoyment are 1–5 scales where higher difficulty means harder and
higher enjoyment means more pleasant. ``discomfort_notes`` and ``notes`` are
free text; nothing is converted into an invented numeric score.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime

_RPE_MIN = 0
_RPE_MAX = 10
_SCALE_MIN = 1
_SCALE_MAX = 5
_FEEDBACK_PATCH_KEYS = frozenset(
    {
        "session_rpe",
        "perceived_difficulty",
        "enjoyment",
        "discomfort_notes",
        "notes",
        "planned_workout_id",
    }
)


def _require_optional_text(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-blank string, got {value!r}")
    return value


def _require_optional_rpe(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"session_rpe must be an integer in 0..10, got {value!r}")
    if not (_RPE_MIN <= value <= _RPE_MAX):
        raise ValueError(f"session_rpe must be in 0..10, got {value}")
    return value


def _require_optional_scale(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer in 1..5, got {value!r}")
    if not (_SCALE_MIN <= value <= _SCALE_MAX):
        raise ValueError(f"{field_name} must be in 1..5, got {value}")
    return value


def _require_optional_id(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer, got {value!r}")
    if value <= 0:
        raise ValueError(f"{field_name} must be a positive integer, got {value}")
    return value


@dataclass(frozen=True, kw_only=True)
class ActivityFeedback:
    """A local feedback record for one activity or one untracked workout.

    Exactly one anchor applies:

    - tracked: ``activity_source`` and ``external_activity_id`` are both set;
      ``planned_workout_id`` is optional.
    - untracked: ``is_untracked`` is true, ``planned_workout_id`` is required
      and the activity identity is absent.

    ``session_rpe`` is a local 0..10 integer, ``perceived_difficulty`` and
    ``enjoyment`` are optional 1..5 scales, and ``discomfort_notes``/``notes``
    are free-form text. At least one of them must be meaningful. Timestamps
    must be timezone-aware.
    """

    id: int | None = None
    activity_source: str | None = None
    external_activity_id: str | None = None
    planned_workout_id: int | None = None
    is_untracked: bool = False
    session_rpe: int | None = None
    perceived_difficulty: int | None = None
    enjoyment: int | None = None
    discomfort_notes: str | None = None
    notes: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.is_untracked, bool):
            raise TypeError(f"is_untracked must be a boolean, got {self.is_untracked!r}")
        _require_optional_text(self.activity_source, "activity_source")
        _require_optional_text(self.external_activity_id, "external_activity_id")
        _require_optional_id(self.planned_workout_id, "planned_workout_id")

        has_identity = self.activity_source is not None and self.external_activity_id is not None
        if (self.activity_source is None) != (self.external_activity_id is None):
            raise ValueError("activity_source and external_activity_id must be provided together")
        if self.is_untracked:
            if has_identity:
                raise ValueError("untracked feedback must not carry a recorded activity identity")
            if self.planned_workout_id is None:
                raise ValueError("untracked feedback requires a planned_workout_id")
        elif not has_identity:
            raise ValueError(
                "feedback requires activity_source and external_activity_id, "
                "or an explicit untracked planned workout"
            )

        rpe = _require_optional_rpe(self.session_rpe)
        difficulty = _require_optional_scale(self.perceived_difficulty, "perceived_difficulty")
        enjoyment = _require_optional_scale(self.enjoyment, "enjoyment")
        for name in ("notes", "discomfort_notes"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} must be a string, got {value!r}")
        observed = (
            rpe is not None
            or difficulty is not None
            or enjoyment is not None
            or (self.notes is not None and bool(self.notes.strip()))
            or (self.discomfort_notes is not None and bool(self.discomfort_notes.strip()))
        )
        if not observed:
            raise ValueError(
                "activity feedback requires an RPE, difficulty, enjoyment, or non-blank notes"
            )
        for name in ("created_at", "updated_at"):
            value = getattr(self, name)
            if value is not None and value.tzinfo is None:
                raise ValueError(f"activity feedback {name} must be timezone-aware")


@dataclass(frozen=True, kw_only=True)
class ActivityFeedbackView:
    """Read model: stored feedback plus evidence about its links.

    Provider exertion (``perceived_effort`` on the imported activity) is
    reported separately from the local ``session_rpe``. Missing links are
    explicit: a feedback record may outlive an activity reimport or a deleted
    planned workout, and callers can see that instead of guessing.
    """

    feedback: ActivityFeedback
    provider_perceived_effort: int | None = None
    recorded_activity_found: bool = False
    planned_workout_found: bool = False


def _patch_rpe(value: object) -> int | None:
    return _require_optional_rpe(value)


def _patch_notes(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"notes must be a string, got {value!r}")
    return value


def apply_activity_feedback_patch(
    feedback: ActivityFeedback,
    patch: Mapping[str, object],
) -> ActivityFeedback:
    """Return a corrected record; omitted keys keep their value.

    A present ``None`` explicitly clears ``session_rpe``,
    ``perceived_difficulty``, ``enjoyment``, ``discomfort_notes``, ``notes`` or
    ``planned_workout_id``. The stable activity identity and the
    tracked/untracked mode are immutable — a different activity needs a new
    record. The planned-workout link is mutable and, when changed, must point
    to an existing workout. The resulting record must still satisfy domain
    invariants.
    """
    if not isinstance(patch, Mapping):
        raise TypeError(f"patch must be a mapping, got {patch!r}")
    unknown = set(patch) - _FEEDBACK_PATCH_KEYS
    if unknown:
        raise ValueError(f"unsupported activity feedback fields: {sorted(unknown)}")

    session_rpe = feedback.session_rpe
    perceived_difficulty = feedback.perceived_difficulty
    enjoyment = feedback.enjoyment
    discomfort_notes = feedback.discomfort_notes
    notes = feedback.notes
    planned_workout_id = feedback.planned_workout_id
    for key, value in patch.items():
        if key == "session_rpe":
            session_rpe = _patch_rpe(value)
        elif key == "perceived_difficulty":
            perceived_difficulty = _require_optional_scale(value, "perceived_difficulty")
        elif key == "enjoyment":
            enjoyment = _require_optional_scale(value, "enjoyment")
        elif key == "discomfort_notes":
            discomfort_notes = _patch_notes(value)
        elif key == "notes":
            notes = _patch_notes(value)
        else:
            planned_workout_id = _require_optional_id(value, "planned_workout_id")
    return replace(
        feedback,
        session_rpe=session_rpe,
        perceived_difficulty=perceived_difficulty,
        enjoyment=enjoyment,
        discomfort_notes=discomfort_notes,
        notes=notes,
        planned_workout_id=planned_workout_id,
    )
