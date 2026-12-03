"""Deterministic analytics — pure functions over domain data only."""

from pacebase.analytics.efficiency import EfficiencyResult, calculate_efficiency
from pacebase.analytics.history import (
    AthleteSummaryResult,
    PeriodSummary,
    PeriodTrainingSummaryResult,
    RollingTrainingSummaryResult,
    TrainingHistoryResult,
    calculate_athlete_summary,
    calculate_period_summary,
    calculate_rolling_summaries,
    calculate_training_history,
)
from pacebase.analytics.recovery import RecoveryResult, calculate_recovery
from pacebase.analytics.trail_readiness import (
    SessionLoadContextResult,
    TrailRaceReadinessResult,
    TrainingContext,
    calculate_session_load_context,
    calculate_trail_race_readiness,
    calculate_training_context,
)
from pacebase.analytics.volume import VolumeResult, calculate_volume

__all__ = [
    "AthleteSummaryResult",
    "EfficiencyResult",
    "PeriodSummary",
    "PeriodTrainingSummaryResult",
    "RecoveryResult",
    "RollingTrainingSummaryResult",
    "SessionLoadContextResult",
    "TrailRaceReadinessResult",
    "TrainingContext",
    "TrainingHistoryResult",
    "VolumeResult",
    "calculate_athlete_summary",
    "calculate_efficiency",
    "calculate_period_summary",
    "calculate_recovery",
    "calculate_rolling_summaries",
    "calculate_session_load_context",
    "calculate_trail_race_readiness",
    "calculate_training_context",
    "calculate_training_history",
    "calculate_volume",
]
