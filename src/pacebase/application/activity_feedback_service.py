"""Application service — locally authored activity feedback.

Translates caller input into validated :class:`ActivityFeedback` records,
derives canonical request fingerprints for safe retries, supplies timestamps
and delegates persistence. Provider exertion is never modified here: the
repository read model reports it separately from the local RPE.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Protocol

from pacebase.domain.activity_feedback import (
    ActivityFeedback,
    ActivityFeedbackView,
    apply_activity_feedback_patch,
)
from pacebase.domain.errors import NotFoundError


class _FeedbackRepository(Protocol):
    """Repository surface used by :class:`ActivityFeedbackService`."""

    async def save_activity_feedback(
        self,
        feedback: ActivityFeedback,
        *,
        idempotency_key: str | None = None,
        request_fingerprint: str | None = None,
    ) -> ActivityFeedbackView: ...

    async def update_activity_feedback_atomic(
        self,
        feedback_id: int,
        apply: Callable[[ActivityFeedback], ActivityFeedback],
    ) -> ActivityFeedbackView: ...

    async def get_activity_feedback(self, feedback_id: int) -> ActivityFeedbackView | None: ...

    async def list_activity_feedback(
        self,
        *,
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        planned_workout_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[ActivityFeedbackView]: ...


def _coerce_untracked(untracked: object) -> bool:
    if not isinstance(untracked, bool):
        raise TypeError(f"untracked must be a boolean, got {untracked!r}")
    return untracked


def activity_feedback_fingerprint(
    *,
    activity_source: str | None,
    external_activity_id: str | None,
    planned_workout_id: int | None,
    untracked: bool,
    session_rpe: int | None,
    perceived_difficulty: int | None,
    enjoyment: int | None,
    discomfort_notes: str | None,
    notes: str | None,
) -> str:
    """Canonical fingerprint for idempotent retry comparison."""
    payload: dict[str, Any] = {
        "activity_source": activity_source,
        "external_activity_id": external_activity_id,
        "planned_workout_id": planned_workout_id,
        "is_untracked": untracked,
        "session_rpe": session_rpe,
        "perceived_difficulty": perceived_difficulty,
        "enjoyment": enjoyment,
        "discomfort_notes": discomfort_notes,
        "notes": notes,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ActivityFeedbackService:
    """Use cases for recording, correcting and reading activity feedback."""

    def __init__(self, *, repository: _FeedbackRepository) -> None:
        self._repository = repository

    async def record_activity_feedback(
        self,
        *,
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        planned_workout_id: int | None = None,
        untracked: bool = False,
        session_rpe: int | None = None,
        perceived_difficulty: int | None = None,
        enjoyment: int | None = None,
        discomfort_notes: str | None = None,
        notes: str | None = None,
        idempotency_key: str | None = None,
    ) -> ActivityFeedbackView:
        """Record one feedback observation.

        A tracked record requires the stable activity identity. An explicit
        ``untracked=True`` record requires ``planned_workout_id`` and must not
        carry an activity identity. At least one of ``session_rpe``,
        ``perceived_difficulty``, ``enjoyment``, ``discomfort_notes`` or a
        non-blank ``notes`` value is required.
        """
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str) or not idempotency_key.strip()
        ):
            raise ValueError("idempotency_key must be a non-blank string")
        is_untracked = _coerce_untracked(untracked)
        now = datetime.now(tz=UTC)
        feedback = ActivityFeedback(
            activity_source=activity_source,
            external_activity_id=external_activity_id,
            planned_workout_id=planned_workout_id,
            is_untracked=is_untracked,
            session_rpe=session_rpe,
            perceived_difficulty=perceived_difficulty,
            enjoyment=enjoyment,
            discomfort_notes=discomfort_notes,
            notes=notes,
            created_at=now,
            updated_at=now,
        )
        if idempotency_key is None:
            return await self._repository.save_activity_feedback(feedback)
        fingerprint = activity_feedback_fingerprint(
            activity_source=activity_source,
            external_activity_id=external_activity_id,
            planned_workout_id=planned_workout_id,
            untracked=is_untracked,
            session_rpe=session_rpe,
            perceived_difficulty=perceived_difficulty,
            enjoyment=enjoyment,
            discomfort_notes=discomfort_notes,
            notes=notes,
        )
        return await self._repository.save_activity_feedback(
            feedback,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
        )

    async def update_activity_feedback(
        self,
        feedback_id: int,
        *,
        patch: Mapping[str, object],
    ) -> ActivityFeedbackView:
        """Correct feedback with explicit null clears.

        Omitted keys keep their value; a present ``None`` clears
        ``session_rpe``, ``perceived_difficulty``, ``enjoyment``,
        ``discomfort_notes``, ``notes`` or ``planned_workout_id``. The stable
        activity identity and the untracked mode cannot be changed. The
        planned-workout link may be changed to an existing workout; an
        unchanged link whose workout was deleted is preserved so the record
        remains correctable. The patch is merged into the latest row in one
        transaction, so concurrent corrections of other fields are kept.
        """
        await self._require(feedback_id)
        now = datetime.now(tz=UTC)

        def apply(latest: ActivityFeedback) -> ActivityFeedback:
            updated = apply_activity_feedback_patch(latest, patch)
            return replace(updated, updated_at=now)

        return await self._repository.update_activity_feedback_atomic(feedback_id, apply)

    async def get_activity_feedback(self, feedback_id: int) -> ActivityFeedbackView:
        return await self._require(feedback_id)

    async def list_activity_feedback(
        self,
        *,
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        planned_workout_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ActivityFeedbackView]:
        if limit < 1 or limit > 200:
            raise ValueError("limit must be in 1..200")
        if offset < 0:
            raise ValueError("offset must be >= 0")
        return list(
            await self._repository.list_activity_feedback(
                activity_source=activity_source,
                external_activity_id=external_activity_id,
                planned_workout_id=planned_workout_id,
                limit=limit,
                offset=offset,
            )
        )

    async def _require(self, feedback_id: int) -> ActivityFeedbackView:
        view = await self._repository.get_activity_feedback(feedback_id)
        if view is None:
            raise NotFoundError(f"activity feedback {feedback_id} not found")
        return view
