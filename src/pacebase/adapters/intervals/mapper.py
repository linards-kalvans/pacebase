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
    activity_type = activity_type_raw.lower() if isinstance(activity_type_raw, str) else "unknown"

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
        training_load=_optional_number(
            payload["icu_training_load"]
            if "icu_training_load" in payload
            else payload.get("training_load"),
            external_id=external_id,
        ),
        perceived_effort=_optional_int(payload.get("perceived_exertion"), external_id=external_id),
    )


def map_wellness(
    payload: Mapping[str, Any], *, source: str, generic_hrv_type: str | None = None
) -> DailyWellness:
    """Map an Intervals wellness payload to a domain ``DailyWellness``.

    Handles both the legacy format (snake_case keys, ``calendar_date`` field)
    and the current API format (camelCase keys, ``id`` as ISO date string).

    ``generic_hrv_type`` is the operator-configured type for the unlabeled
    ``hrv`` field. It is applied only when the generic value is present and
    no explicit non-blank SDNN alias supplies provenance. Unset keeps the
    generic value untyped.
    """
    external_id: str

    # The API uses the date as the id directly (e.g. "2026-08-08")
    id_raw = payload.get("id")
    if isinstance(id_raw, str) and id_raw:
        external_id = id_raw
    else:
        external_id = _external_id(payload, "wellness")

    # The API uses ``id`` as the date; fallback to ``calendar_date`` for legacy.
    date_raw = payload.get("calendar_date")
    if (
        (not isinstance(date_raw, str) or not date_raw)
        and isinstance(id_raw, str)
        and len(id_raw) >= 10
    ):
        # Try using the id directly if it looks like a date
        date_raw = id_raw[:10]  # e.g. "2026-08-08..."
    if not isinstance(date_raw, str):
        raise SourcePayloadError(
            "missing 'calendar_date' or 'id' field",
            external_id=str(id_raw) if id_raw else None,
        )
    day = _parse_iso_date(date_raw, external_id=external_id, field="calendar_date")

    # Handle both camelCase (current API) and snake_case (legacy) keys
    sleep_dur_raw = payload.get("sleepSecs") or payload.get("sleep_duration")
    sleep_hours: float | None
    if isinstance(sleep_dur_raw, (int, float)):
        sleep_hours = float(sleep_dur_raw) / 3600.0
    elif sleep_dur_raw is None:
        sleep_hours = None
    else:
        sleep_hours = None  # malformed → None (preserve None semantic)

    # Preserve provenance: ``hrv`` is unlabeled (type unknown), while
    # ``hrvSDNN`` (current API) and ``hrv_sdnn`` (legacy) explicitly
    # identify an SDNN measurement. Never fall back between the two with
    # truthiness — a zero is still a reported value, and mixing types
    # would corrupt later comparisons. Blank aliases count as absent;
    # other malformed values remain errors rather than borrowing a type.
    hrv_value: int | None = None
    hrv_type: str | None = None
    sdnn_raw = payload.get("hrvSDNN")
    if sdnn_raw is None or sdnn_raw == "":
        sdnn_raw = payload.get("hrv_sdnn")
    if sdnn_raw == "":
        sdnn_raw = None
    if sdnn_raw is not None:
        hrv_value = _optional_int(sdnn_raw, external_id=external_id)
        hrv_type = "sdnn"
    elif payload.get("hrv") is not None:
        hrv_value = _optional_int(payload.get("hrv"), external_id=external_id)
        hrv_type = generic_hrv_type

    return DailyWellness(
        source_updated_at=None,
        date=day,
        resting_hr=_optional_int(
            payload.get("restingHR") or payload.get("resting_hr"),
            external_id=external_id,
        ),
        hrv=hrv_value,
        hrv_type=hrv_type,
        sleep_duration=sleep_hours,
        sleep_score=_optional_number(
            payload.get("sleepScore") or payload.get("sleep_score"),
            external_id=external_id,
        ),
        stress=_optional_number(payload.get("stress"), external_id=external_id),
        readiness=_optional_number(payload.get("readiness"), external_id=external_id),
        weight=_optional_number(payload.get("weight"), external_id=external_id),
        vo2max=_optional_number(payload.get("vo2max"), external_id=external_id),
    )


def _extract_arrays_from_new_format(
    streams_list: list[Mapping[str, Any]],
) -> tuple[list, list, list]:
    """Extract time, heartrate, and velocity_smooth arrays from the new list-based format.

    New Intervals.icu API returns a list like:
    [{type: 'time', data: [0,1,2,...]}, {type: 'heartrate', data: [...]}, ...]
    """
    time_arr: list | None = None
    hr_arr: list | None = None
    vel_arr: list | None = None

    for stream in streams_list:
        if not isinstance(stream, Mapping):
            continue
        stype = stream.get("type")
        data = stream.get("data")
        if not isinstance(data, list):
            continue
        if stype == "time":
            time_arr = data
        elif stype == "heartrate":
            hr_arr = data
        elif stype == "velocity_smooth":
            vel_arr = data

    if time_arr is None or hr_arr is None or vel_arr is None:
        missing = []
        if time_arr is None:
            missing.append("time")
        if hr_arr is None:
            missing.append("heartrate")
        if vel_arr is None:
            missing.append("velocity_smooth")
        raise SourcePayloadError(
            f"streams list missing required stream types: {', '.join(missing)}",
            external_id=None,
        )

    if not (len(time_arr) == len(hr_arr) == len(vel_arr)):
        raise SourcePayloadError(
            f"stream arrays have mismatched lengths (time={len(time_arr)}, hr={len(hr_arr)}, vel={len(vel_arr)})",
            external_id=None,
        )

    return time_arr, hr_arr, vel_arr


def map_run_streams(payload: Mapping[str, Any] | list[Any], *, start_time: datetime) -> RunStreams:
    """Map an Intervals stream payload to ``RunStreams``.

    Handles both the legacy dict format (``payload["streams"]`` with
    nested ``time``/``heartrate``/``velocity_smooth`` arrays) and the
    current list format (``[{type, data}, ...]``).

    ``pace`` is derived from ``velocity_smooth`` as seconds per km.
    ``hr`` is read from ``heartrate``. Times are reconstructed as
    ``start_time + offset_seconds`` from the ``time`` array.
    """
    external_id: str | None = None
    time_arr: Any
    hr_arr: Any
    vel_arr: Any

    # Detect format: list-based (new API) or dict-based (legacy)
    if isinstance(payload, list):
        # New format: list of stream objects
        time_arr, hr_arr, vel_arr = _extract_arrays_from_new_format(payload)
    elif isinstance(payload, Mapping):
        # Legacy format: payload["streams"] dict with nested arrays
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
    else:
        raise SourcePayloadError(
            f"unexpected streams payload type: {type(payload).__name__}",
            external_id=None,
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
