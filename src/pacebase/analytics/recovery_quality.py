"""Per-metric recovery quality with explicit measurement provenance.

This is an additive, versioned contract. It never mixes HRV measurement
types: an unlabeled provider value stays type-unknown and receives no
baseline or deviation claim. The legacy flat recovery contract lives in
:mod:`pacebase.analytics.recovery` and is intentionally unchanged.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from pacebase.domain.entities import HrvReference

METHOD = "mean_non_null_28d"
MINIMUM_SAMPLE_COUNT = 14
WINDOW_DAYS = 28


@dataclass(frozen=True, kw_only=True)
class BaselineQuality:
    """A metric baseline computed strictly before the latest observation."""

    method: str = METHOD
    start_date: date | None = None
    end_date: date | None = None
    sample_count: int = 0
    mean: float | None = None
    sufficient: bool = False


@dataclass(frozen=True, kw_only=True)
class HrvReferenceComparison:
    """A compatible effective-dated HRV band compared with an observation.

    A comparison exists only when reference kind, measurement type and
    unit all agree explicitly. No band is inferred or synthesized.
    """

    source: str = ""
    unit: str = ""
    measurement_type: str = ""
    reference_kind: str = ""
    lower_bound: float = 0.0
    upper_bound: float = 0.0
    effective_date: date | None = None
    status: str = ""
    description: str | None = None


@dataclass(frozen=True, kw_only=True)
class MetricQuality:
    """One metric's latest observation, baseline, deviation and missingness.

    ``metric_type`` is ``None`` when the source did not identify the
    measurement; ``type_known`` distinguishes that from a metric without
    a type dimension (resting HR, sleep duration).
    """

    value: float | None = None
    unit: str = ""
    observed_date: date | None = None
    age_days: int | None = None
    metric_type: str | None = None
    type_known: bool = True
    baseline: BaselineQuality = field(default_factory=BaselineQuality)
    deviation: float | None = None
    freshness: str = "missing"
    reasons: list[str] = field(default_factory=list)
    reference: HrvReferenceComparison | None = None


@dataclass(frozen=True, kw_only=True)
class RecoveryQualityResult:
    """Versioned recovery quality response: evidence only, no advice."""

    schema_version: str = "1.0"
    as_of: date | None = None
    timezone: str | None = None
    method: str = METHOD
    hrv: MetricQuality = field(default_factory=MetricQuality)
    resting_hr: MetricQuality = field(default_factory=MetricQuality)
    sleep: MetricQuality = field(default_factory=MetricQuality)


def _freshness(age_days: int | None) -> str:
    if age_days is None:
        return "missing"
    if age_days <= 0:
        return "fresh"
    if age_days == 1:
        return "delayed"
    return "stale"


def _sample_rows(
    wellness: list[dict[str, Any]],
    field_name: str,
    cutoff: date,
    today: date,
) -> list[tuple[date, float, str | None]]:
    rows: list[tuple[date, float, str | None]] = []
    for record in wellness:
        record_date = record.get("date")
        if type(record_date) is not date or not (cutoff <= record_date <= today):
            continue
        value = record.get(field_name)
        if value is None:
            continue
        metric_type = record.get("hrv_type")
        rows.append(
            (
                record_date,
                float(value),
                metric_type if isinstance(metric_type, str) else None,
            )
        )
    rows.sort(key=lambda row: row[0], reverse=True)
    return rows


def _baseline(
    rows: list[tuple[date, float, str | None]],
    observed_date: date,
    *,
    required_type: str | None = None,
) -> BaselineQuality:
    candidates = [
        value
        for day, value, metric_type in rows
        if day < observed_date and (required_type is None or metric_type == required_type)
    ]
    dates = [
        day
        for day, _value, metric_type in rows
        if day < observed_date and (required_type is None or metric_type == required_type)
    ]
    if not candidates:
        return BaselineQuality()
    return BaselineQuality(
        start_date=min(dates),
        end_date=max(dates),
        sample_count=len(candidates),
        mean=sum(candidates) / len(candidates),
        sufficient=len(candidates) >= MINIMUM_SAMPLE_COUNT,
    )


def _compatible_reference(
    references: Sequence[HrvReference],
    *,
    value: float,
    as_of: date,
    measurement_type: str | None,
    unit: str,
) -> HrvReferenceComparison | None:
    """Select and compare only an explicitly compatible nightly band."""
    if measurement_type is None:
        return None
    selected: HrvReference | None = None
    selected_key: tuple[date, int] | None = None
    for index, reference in enumerate(references):
        if reference.reference_kind != "nightly":
            continue
        if reference.measurement_type != measurement_type:
            continue
        if reference.unit != unit:
            continue
        if reference.effective_date > as_of:
            continue
        key = (reference.effective_date, index)
        if selected_key is None or key > selected_key:
            selected = reference
            selected_key = key
    if selected is None:
        return None
    if value < selected.lower_bound:
        status = "below"
    elif value > selected.upper_bound:
        status = "above"
    else:
        status = "within"
    return HrvReferenceComparison(
        source=selected.source,
        unit=selected.unit,
        measurement_type=selected.measurement_type,
        reference_kind=selected.reference_kind,
        lower_bound=selected.lower_bound,
        upper_bound=selected.upper_bound,
        effective_date=selected.effective_date,
        status=status,
        description=selected.description,
    )


def _metric_quality(
    wellness: list[dict[str, Any]],
    *,
    field_name: str,
    unit: str,
    today: date,
    cutoff: date,
    has_hrv_type: bool = False,
    hrv_references: Sequence[HrvReference] = (),
) -> MetricQuality:
    rows = _sample_rows(wellness, field_name, cutoff, today)
    if not rows:
        return MetricQuality(
            unit=unit,
            type_known=not has_hrv_type,
            freshness="missing",
            reasons=["no_observations"],
        )

    observed_date, value, metric_type = rows[0]
    age_days = max((today - observed_date).days, 0)
    freshness = _freshness(age_days)

    if has_hrv_type and metric_type is None:
        # No type claim and no comparable baseline: the value is still
        # an observation, but it must not be compared with typed data.
        return MetricQuality(
            value=value,
            unit=unit,
            observed_date=observed_date,
            age_days=age_days,
            metric_type=None,
            type_known=False,
            baseline=BaselineQuality(),
            deviation=None,
            freshness=freshness,
            reasons=["hrv_type_unknown"],
        )

    baseline = _baseline(rows, observed_date, required_type=metric_type if has_hrv_type else None)
    reasons: list[str] = []
    if baseline.sample_count == 0:
        reasons.append("no_baseline")
    elif not baseline.sufficient:
        reasons.append("insufficient_baseline")

    deviation = value - baseline.mean if baseline.mean is not None else None
    reference = (
        _compatible_reference(
            hrv_references,
            value=value,
            as_of=observed_date,
            measurement_type=metric_type,
            unit=unit,
        )
        if has_hrv_type
        else None
    )
    return MetricQuality(
        value=value,
        unit=unit,
        observed_date=observed_date,
        age_days=age_days,
        # Only HRV has a measurement-type dimension. Resting HR and sleep
        # must never inherit an HRV type from the same daily row.
        metric_type=metric_type if has_hrv_type else None,
        type_known=True,
        baseline=baseline,
        deviation=deviation,
        freshness=freshness,
        reasons=reasons,
        reference=reference,
    )


def calculate_recovery_quality(
    wellness: list[dict[str, Any]],
    *,
    today: date,
    timezone_name: str | None = None,
    hrv_references: Sequence[HrvReference] = (),
) -> RecoveryQualityResult:
    """Compute per-metric recovery quality as of an athlete-local day.

    Observations after ``today`` are ignored. Each metric's baseline is
    anchored to the assessment-day 28-day window and excludes the latest
    observation. HRV baselines only contain rows with the same known
    measurement type as the latest HRV observation. An explicit
    effective-dated HRV reference is compared only when its nightly
    kind, measurement type and unit all agree with the observation.
    """
    cutoff = today - timedelta(days=WINDOW_DAYS - 1)
    return RecoveryQualityResult(
        as_of=today,
        timezone=timezone_name,
        hrv=_metric_quality(
            wellness,
            field_name="hrv",
            unit="ms",
            today=today,
            cutoff=cutoff,
            has_hrv_type=True,
            hrv_references=hrv_references,
        ),
        resting_hr=_metric_quality(
            wellness,
            field_name="resting_hr",
            unit="bpm",
            today=today,
            cutoff=cutoff,
        ),
        sleep=_metric_quality(
            wellness,
            field_name="sleep_duration",
            unit="hours",
            today=today,
            cutoff=cutoff,
        ),
    )
