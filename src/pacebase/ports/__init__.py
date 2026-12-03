"""Protocol interfaces — no adapter or framework imports allowed here."""

from pacebase.ports.repositories import (
    ActivityReader,
    GoalReader,
    RepositoryProtocol,
    SyncStateReader,
    SyncStateWriter,
    WellnessReader,
)
from pacebase.ports.source import SourceAdapter

__all__ = [
    "ActivityReader",
    "GoalReader",
    "RepositoryProtocol",
    "SourceAdapter",
    "SyncStateReader",
    "SyncStateWriter",
    "WellnessReader",
]
