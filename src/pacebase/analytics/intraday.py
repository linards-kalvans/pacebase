"""Descriptive statistics over recorded samples, without gap filling."""

import math
from collections.abc import Iterable
from typing import Any


def _stats(samples: Iterable[Any], *, allow_zero: bool = False) -> dict[str, float | int | None]:
    values = [
        v
        for v in samples
        if isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(v)
        and (v > 0 or (allow_zero and v == 0))
    ]
    return {
        "sample_count": len(values),
        "min": min(values, default=None),
        "max": max(values, default=None),
        "mean": sum(values) / len(values) if values else None,
    }


def intraday_statistics(data: dict[str, Any]) -> dict[str, Any]:
    """Report unweighted sample means. HRV readings do not replace the overnight series."""
    return {
        "heart_rate_bpm": _stats(
            row[1]
            for row in data.get("daily_heart_rate", {}).get("heartRateValues", [])
            if len(row) > 1
        ),
        "hrv_ms": _stats(row.get("hrvValue") for row in data.get("hrv_readings", [])),
        "body_battery": _stats(
            (
                row[1]
                for report in data.get("body_battery", [])
                for row in report.get("bodyBatteryValuesArray", [])
                if len(row) > 1
            ),
            allow_zero=True,
        ),
    }
