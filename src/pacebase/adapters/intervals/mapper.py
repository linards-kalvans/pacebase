"""Provider JSON → domain entity mappers for Intervals.icu."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

from pacebase.domain.entities import Activity, DailyWellness, RunStreams
from pacebase.domain.errors import SourcePayloadError


def _external_id(payload: Mapping[str, Any], entity_type: str) -> str:
    raw = payload.get("id")
    if not isinstance(raw, str) or not raw:
        raise SourcePayloadError(
            f"missing or invalid 'id' field for {entity_type}",
            external_id=str(raw) if raw else None,
        )
    return raw


def _parse_iso(value: str, *, external_id: str, field: str) -> datetime:
    try:
        # Accept both naive and tz-aware ISO formats.
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise SourcePayloadError(
            f"unparseable timestamp for {field}: {value!r}",
            external_id=external_id,
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _parse_iso_date(value: str, *, external_id: str, field: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise SourcePayloadError(
            f"unparseable date for {field}: {value!r}",
            external_id=external_id,
        ) from exc


def _optional_int(value: Any, *, external_id: str | None = None) -> int | None:
    """Parse an optional integer-typed provider field."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError as exc:
            raise SourcePayloadError(
                f"non-numeric value: {value!r}",
                external_id=external_id,
            ) from exc
    raise SourcePayloadError(
        f"unsupported numeric type: {type(value).__name__}",
        external_id=external_id,
    )


def _optional_number(value: Any, *, external_id: str | None = None) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            if "." in value:
                return float(value)
            return int(value)
        except ValueError as exc:
            raise SourcePayloadError(
                f"non-numeric value: {value!r}",
                external_id=external_id,
            ) from exc
    raise SourcePayloadError(
        f"unsupported numeric type: {type(value).__name__}",
        external_id=external_id,
    )


def map_activity(payload: Mapping[str, Any], *, source: str) -> Activity:
    """Map an Intervals activity payload to a domain ``Activity``."""
    external_id = _external_id(payload, "activity")
    start_raw = payload.get("start_date_local")
    if not isinstance(start_raw, str):
        raise SourcePayloadError(
            "missing 'start_date_local' field",
            external_id=external_id,
        )
    start_time = _parse_iso(start_raw, external_id=external_id, field="start_date_local")
    # Normalise to UTC for canonical storage; source timestamps retained
    # in UTC while tests assert UTC hour/day.
    start_time = start_time.astimezone(UTC)

    source_updated_at: datetime | None = None
    updated_raw = payload.get("updated")
    if isinstance(updated_raw, str):
        source_updated_at = _parse_iso(
            updated_raw, external_id=external_id, field="updated"
        ).astimezone(UTC)

    activity_type_raw = payload.get("type")
    activity_type = activity_type_raw.lower() if isinstance(activity_type_raw, str) else "run"

    return Activity(
        source=source,
        external_id=external_id,
        activity_type=activity_type,
        start_time=start_time,
        source_updated_at=source_updated_at,
        duration=_optional_int(payload.get("elapsed_time"), external_id=external_id),
        distance=_optional_number(payload.get("distance"), external_id=external_id),
        elevation_gain=_optional_number(
            payload.get("total_elevation_gain"), external_id=external_id
        ),
        average_hr=_optional_int(payload.get("average_heartrate"), external_id=external_id),
        max_hr=_optional_int(payload.get("max_heartrate"), external_id=external_id),
        average_pace=None,
        average_speed=_optional_number(payload.get("average_speed"), external_id=external_id),
        training_load=_optional_number(payload.get("training_load"), external_id=external_id),
        perceived_effort=_optional_int(payload.get("perceived_exertion"), external_id=external_id),
    )


def map_wellness(payload: Mapping[str, Any], *, source: str) -> DailyWellness:
    """Map an Intervals wellness payload to a domain ``DailyWellness``."""
    external_id = _external_id(payload, "wellness")
    date_raw = payload.get("calendar_date")
    if not isinstance(date_raw, str):
        raise SourcePayloadError(
            "missing 'calendar_date' field",
            external_id=external_id,
        )
    day = _parse_iso_date(date_raw, external_id=external_id, field="calendar_date")

    sleep_dur_raw = payload.get("sleep_duration")
    sleep_hours: float | None
    if isinstance(sleep_dur_raw, (int, float)):
        sleep_hours = float(sleep_dur_raw) / 3600.0
    elif sleep_dur_raw is None:
        sleep_hours = None
    else:
        sleep_hours = None  # malformed → None (preserve None semantic)

    return DailyWellness(
        source_updated_at=None,
        date=day,
        resting_hr=_optional_int(payload.get("resting_hr"), external_id=external_id),
        hrv=_optional_int(payload.get("hrv"), external_id=external_id),
        sleep_duration=sleep_hours,
        sleep_score=_optional_number(payload.get("sleep_score"), external_id=external_id),
        stress=_optional_number(payload.get("stress"), external_id=external_id),
        readiness=_optional_number(payload.get("readiness"), external_id=external_id),
        weight=_optional_number(payload.get("weight"), external_id=external_id),
        vo2max=_optional_number(payload.get("vo2max"), external_id=external_id),
    )


def map_run_streams(payload: Mapping[str, Any], *, start_time: datetime) -> RunStreams:
    """Map an Intervals stream payload to ``RunStreams``.

    ``pace`` is derived from ``velocity_smooth`` as seconds per km.
    ``hr`` is read from ``heartrate``. Times are reconstructed as
    ``start_time + offset_seconds`` from the ``time`` array.
    """
    external_id = _external_id(payload, "activity_streams")
    streams_obj = payload.get("streams")
    if not isinstance(streams_obj, Mapping):
        raise SourcePayloadError(
            "missing 'streams' object",
            external_id=external_id,
        )

    time_arr = streams_obj.get("time")
    hr_arr = streams_obj.get("heartrate")
    vel_arr = streams_obj.get("velocity_smooth")

    if (
        not isinstance(time_arr, list)
        or not isinstance(hr_arr, list)
        or not isinstance(vel_arr, list)
    ):
        raise SourcePayloadError(
            "streams missing required 'time', 'heartrate', or 'velocity_smooth' arrays",
            external_id=external_id,
        )

    if not (len(time_arr) == len(hr_arr) == len(vel_arr)):
        raise SourcePayloadError(
            "stream arrays have mismatched lengths",
            external_id=external_id,
        )

    hr_pairs: list[tuple[datetime, float]] = []
    pace_pairs: list[tuple[datetime, float]] = []
    for idx, t_val in enumerate(time_arr):
        try:
            offset = float(t_val)
        except (TypeError, ValueError) as exc:
            raise SourcePayloadError(
                f"non-numeric 'time' value at index {idx}: {t_val!r}",
                external_id=external_id,
            ) from exc
        ts = start_time + timedelta(seconds=offset)
        try:
            hr_v = float(hr_arr[idx])
        except (TypeError, ValueError) as exc:
            raise SourcePayloadError(
                f"non-numeric 'heartrate' value at index {idx}",
                external_id=external_id,
            ) from exc
        try:
            vel_v = float(vel_arr[idx])
        except (TypeError, ValueError) as exc:
            raise SourcePayloadError(
                f"non-numeric 'velocity_smooth' value at index {idx}",
                external_id=external_id,
            ) from exc
        hr_pairs.append((ts, hr_v))
        # Skip zero/negative velocity — they would yield 0.0 pace which
        # would corrupt downstream analytics. Absent samples are
        # recorded by their absence in the list, not by a sentinel.
        if vel_v > 0:
            pace_pairs.append((ts, 1000.0 / vel_v))

    return RunStreams(hr=hr_pairs, pace=pace_pairs)
