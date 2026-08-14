"""Pure date-window planner for Intervals.icu sync requests.

Encapsulates the bootstrap-vs-incremental rules so SyncService does not
need to compute calendar bounds itself. The module is deliberately
free of HTTP, SQLite, and adapter imports: ``plan_bootstrap`` and
``plan_incremental`` are pure functions of their arguments.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from pacebase.domain.errors import ConfigurationError

# Incremental re-fetch overlap window. Provider revisions to records
# older than the last terminal run are captured within this buffer.
OVERLAP_DAYS = 7

# Default bootstrap lookback when no explicit ``bootstrap_oldest`` is
# configured: athlete-local today minus 10 calendar years.
BOOTSTRAP_YEARS = 10


@dataclass(frozen=True, kw_only=True)
class SyncDateWindow:
    """Athlete-local inclusive date range for one sync request."""

    oldest: date
    newest: date


class DateWindowPlanner:
    """Produce ``SyncDateWindow`` instances for bootstrap and incremental syncs.

    Construction captures ``today`` once. ``plan_bootstrap`` and
    ``plan_incremental`` are pure functions of their arguments and
    never read the wall clock.
    """

    def __init__(self, *, today: date) -> None:
        self._today = today

    @property
    def today(self) -> date:
        """The athlete-local calendar date used for ``newest``."""
        return self._today

    def plan_bootstrap(self, *, bootstrap_date: date | None = None) -> SyncDateWindow:
        """Return the bootstrap window.

        With an explicit ``bootstrap_date`` (from settings or CLI),
        ``oldest`` equals that date. Without one, fall back to
        ``today`` minus ``BOOTSTRAP_YEARS`` calendar years (Feb 29
        normalised to Feb 28 when the replacement date is invalid).
        ``newest`` is always ``today``.

        A ``bootstrap_date`` strictly after ``today`` raises
        ``ConfigurationError``.
        """
        if bootstrap_date is not None:
            if bootstrap_date > self._today:
                raise ConfigurationError(
                    f"PACEBASE_BOOTSTRAP_OLDEST ({bootstrap_date.isoformat()}) is in the future; "
                    "must be today or earlier"
                )
            oldest = bootstrap_date
        else:
            try:
                oldest = self._today.replace(year=self._today.year - BOOTSTRAP_YEARS)
            except ValueError:
                # Feb 29 in a non-leap target year — clamp to Feb 28.
                oldest = self._today.replace(year=self._today.year - BOOTSTRAP_YEARS, day=28)
        return SyncDateWindow(oldest=oldest, newest=self._today)

    def plan_incremental(
        self,
        *,
        now: datetime,
        timezone: ZoneInfo,
    ) -> SyncDateWindow:
        """Return the incremental window for a prior terminal run.

        ``now`` is converted to the athlete's configured timezone; the
        local calendar date becomes the baseline. ``oldest`` is the
        baseline minus ``OVERLAP_DAYS``; ``newest`` is the planner's
        canonical ``today`` — not the baseline's day — so a sync run
        that starts just before midnight still queries the new day.
        """
        if now.tzinfo is None:
            raise ConfigurationError("incremental 'now' must be timezone-aware")
        local_now = now.astimezone(timezone)
        baseline_day = local_now.date()
        oldest = baseline_day - timedelta(days=OVERLAP_DAYS)
        return SyncDateWindow(oldest=oldest, newest=self._today)
