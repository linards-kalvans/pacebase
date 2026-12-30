"""Conservative comparison of a Garmin workout with recorded FIT laps.

Zone targets cannot be assessed without a dated zone configuration. A custom
range is assessed against a lap average, never described as time in target.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Any

_MAX_STEPS = 1000
_MAX_LAPS = 2000


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _integer(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number.is_integer() else None


def _expand(steps: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    result: list[dict[str, Any]] = []
    warnings: list[str] = []
    original_indices: dict[int, int] = {}
    for step in steps:
        kind = step.get("durationType")
        if isinstance(kind, str) and kind.startswith("REPEAT_"):
            start = _integer(step.get("durationValue"))
            repeats = _integer(step.get("targetValue"))
            if (
                kind != "REPEAT_UNTIL_STEPS_CMPLT"
                or start not in original_indices
                or repeats is None
                or repeats < 1
            ):
                warnings.append("unsupported or invalid repeat instruction")
                continue
            group = result[original_indices[start] :]
            if not group or len(result) + len(group) * (repeats - 1) > _MAX_STEPS:
                warnings.append("repeat instruction exceeds comparison limit")
                continue
            result.extend(group * (repeats - 1))
        else:
            idx = _integer(step.get("stepIndex"))
            if idx is not None:
                if idx in original_indices:
                    warnings.append("duplicate workout step identifier")
                else:
                    original_indices[idx] = len(result)
            result.append(step)
        if len(result) > _MAX_STEPS:
            return [], ["workout exceeds comparison limit"]
    return result, warnings


def _lap_speed(lap: dict[str, Any]) -> float | None:
    speed = _number(lap.get("enhanced_avg_speed"))
    return speed if speed is not None else _number(lap.get("avg_speed"))


def _actual(lap: dict[str, Any]) -> dict[str, Any]:
    speed = _lap_speed(lap)
    return {
        "elapsed_time_s": _number(lap.get("total_elapsed_time")),
        "timer_time_s": _number(lap.get("total_timer_time")),
        "distance_m": _number(lap.get("total_distance")),
        "average_heart_rate_bpm": _number(lap.get("avg_heart_rate")),
        "average_speed_m_per_s": speed,
        "pace_s_per_km": 1000 / speed if speed is not None and speed > 0 else None,
        "start_time": lap.get("start_time"),
        "end_time": lap.get("timestamp"),
        "lap_index": lap.get("message_index"),
    }


def _compliance(step: dict[str, Any], lap: dict[str, Any] | None) -> dict[str, Any]:
    unknown = {"value": None, "method": None}
    if lap is None or _number(step.get("targetValue")) != 0:
        return unknown
    low, high = _number(step.get("targetValueLow")), _number(step.get("targetValueHigh"))
    if low is None or high is None or low > high:
        return unknown
    kind = step.get("targetType")
    if kind == "SPEED":
        actual, method = _lap_speed(lap), "lap_average_speed"
    elif kind == "HEART_RATE" and low > 100 and high > 100:
        actual, method = _number(lap.get("avg_heart_rate")), "lap_average_heart_rate"
        low, high = low - 100, high - 100
    else:
        return unknown
    if actual is None:
        return unknown
    return {"value": low <= actual <= high, "method": method}


def _sequence_supported(steps: list[dict[str, Any]], laps: list[dict[str, Any]]) -> bool:
    if not steps or len(steps) != len(laps):
        return False
    if len({_number(s.get("durationValue")) for s in steps}) < 2:
        return False
    for step, lap in zip(steps, laps, strict=True):
        # A timed interval can be identified by the complete sequence of
        # different timer durations, never just by a regular auto-lap.
        if lap.get("lap_trigger") not in ("time", "session_end"):
            return False
        expected, actual = _number(step.get("durationValue")), _number(lap.get("total_timer_time"))
        if (
            step.get("durationType") != "TIME"
            or expected is None
            or expected <= 0
            or actual is None
        ):
            return False
        if abs(actual - expected) > max(5.0, expected * 0.05):
            return False
        lap_id, step_id = _integer(lap.get("wkt_step_index")), _integer(step.get("stepIndex"))
        if lap_id is not None and lap_id != step_id:
            return False
    return True


def compare_workout(projection: dict[str, Any], fit: dict[str, Any]) -> dict[str, Any]:
    """Compare distinct workout steps with FIT evidence without guessing through gaps."""
    workouts = projection.get("workouts", [])
    laps = fit.get("laps", [])
    if not isinstance(workouts, list) or not isinstance(laps, list):
        return {"steps": [], "unmatched_laps": [], "ambiguities": ["invalid data"]}
    if len(laps) > _MAX_LAPS or "laps" in fit.get("truncated", []):
        return {"steps": [], "unmatched_laps": [], "ambiguities": ["lap limit exceeded"]}
    laps = [lap for lap in laps if isinstance(lap, dict)]
    if not workouts:
        return {"steps": [], "unmatched_laps": laps, "ambiguities": []}
    if len(workouts) != 1 or not isinstance(workouts[0], dict):
        return {
            "steps": [],
            "unmatched_laps": laps,
            "ambiguities": ["multiple workouts cannot be assigned to laps"],
        }
    raw_steps = workouts[0].get("steps", [])
    if not isinstance(raw_steps, list) or not all(isinstance(step, dict) for step in raw_steps):
        return {"steps": [], "unmatched_laps": laps, "ambiguities": ["invalid workout steps"]}
    steps, ambiguities = _expand(raw_steps)
    ids = [_integer(step.get("stepIndex")) for step in steps]
    counts = Counter(ids)
    by_id: dict[int, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for i, lap in enumerate(laps):
        idx = _integer(lap.get("wkt_step_index"))
        if idx is not None and lap.get("lap_trigger") not in {
            "distance",
            "position_start",
            "position_lap",
            "position_waypoint",
            "position_marked",
        }:
            by_id[idx].append((i, lap))
    has_identifiers = bool(by_id)
    invalid_structure = bool(ambiguities)
    sequential = not invalid_structure and _sequence_supported(steps, laps)
    matched: set[int] = set()
    seen: Counter[int | None] = Counter()
    output = []
    for position, (step, idx) in enumerate(zip(steps, ids, strict=True)):
        occurrence = seen[idx]
        seen[idx] += 1
        lap = None
        method = "unmatched"
        if sequential:
            lap = laps[position]
            method = (
                "fit_workout_step_index"
                if _integer(lap.get("wkt_step_index")) is not None
                else "workout_lap_trigger_and_duration"
            )
            matched.add(position)
        elif (
            idx is not None
            and by_id[idx]
            and len(by_id[idx]) == counts[idx]
            and not invalid_structure
        ):
            lap_index, lap = by_id[idx][occurrence]
            matched.add(lap_index)
            method = "fit_workout_step_index"
        elif idx is not None and by_id[idx]:
            method = "ambiguous"
            message = f"step {idx} has {counts[idx]} expected and {len(by_id[idx])} recorded laps"
            if message not in ambiguities:
                ambiguities.append(message)
        output.append(
            {
                "step_index": idx,
                "occurrence": occurrence + 1,
                "step": step,
                "duration_unit": {"TIME": "s", "DISTANCE": "m", "REPS": "repetitions"}.get(
                    step.get("durationType", "")
                ),
                "target_unit": (
                    "zone"
                    if step.get("targetValue")
                    else {
                        "SPEED": "m/s",
                        "HEART_RATE": "percent_max_or_bpm_plus_100",
                        "POWER": "percent_ftp_or_watts_plus_1000",
                        "CADENCE": "steps/min",
                    }.get(step.get("targetType", ""))
                ),
                "match_method": method,
                "actual": _actual(lap) if lap else None,
                "compliance": _compliance(step, lap),
            }
        )
    return {
        "steps": output,
        "unmatched_steps": [
            {"step_index": item["step_index"], "occurrence": item["occurrence"]}
            for item in output
            if item["actual"] is None
        ],
        "possible_skips": [
            {"step_index": idx, "missing_count": count - len(by_id[idx])}
            for idx, count in counts.items()
            if not sequential and idx is not None and has_identifiers and count > len(by_id[idx])
        ],
        "unmatched_laps": [lap for i, lap in enumerate(laps) if i not in matched],
        "ambiguities": ambiguities,
    }
