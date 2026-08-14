"""Unit tests for ``pacebase.application.sync_window``.

Covers the bootstrap window planner:
- Explicit bootstrap date wins over fallback.
- Missing bootstrap date falls back to a 10-year window.
- Future bootstrap date is rejected as a configuration error.
- Incremental windows respect the athlete's IANA timezone when
  picking the ``oldest`` boundary date.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from pacebase.application.sync_window import DateWindowPlanner, SyncDateWindow
from pacebase.domain.errors import ConfigurationError

# ---------------------------------------------------------------------------
# Configured bootstrap date wins
# ---------------------------------------------------------------------------


def test_configured_bootstrap_uses_explicit_start_date() -> None:
    """When ``bootstrap_date`` is configured, oldest == bootstrap_date."""
    planner = DateWindowPlanner(today=date(2026, 8, 13))
    window = planner.plan_bootstrap(bootstrap_date=date(2018, 1, 15))

    assert isinstance(window, SyncDateWindow)
    assert window.oldest == date(2018, 1, 15)
    assert window.newest == date(2026, 8, 13)


# ---------------------------------------------------------------------------
# Fallback bootstrap: 10-year lookback
# ---------------------------------------------------------------------------


def test_bootstrap_falls_back_to_ten_year_window_when_unset() -> None:
    """No bootstrap date → 10-year fallback ending at today."""
    planner = DateWindowPlanner(today=date(2026, 8, 13))
    window = planner.plan_bootstrap()

    assert window.oldest == date(2016, 8, 13)
    assert window.newest == date(2026, 8, 13)


# ---------------------------------------------------------------------------
# Future bootstrap is a configuration error
# ---------------------------------------------------------------------------


def test_bootstrap_in_the_future_raises_configuration_error() -> None:
    """A bootstrap date after today must fail loudly."""
    planner = DateWindowPlanner(today=date(2026, 8, 13))
    with pytest.raises(ConfigurationError):
        planner.plan_bootstrap(bootstrap_date=date(2027, 1, 1))


# ---------------------------------------------------------------------------
# Incremental window honours athlete timezone (Riga)
# ---------------------------------------------------------------------------


def test_riga_timezone_shifts_incremental_oldest_boundary() -> None:
    """``now`` converted into Europe/Riga sets the local-day boundary.

    ``2026-08-10 22:30 UTC`` is ``2026-08-11 01:30`` in Riga (EEST, UTC+3),
    so ``today_local`` is 2026-08-11. With a 7-day incremental window,
    ``oldest`` becomes 2026-08-04 while ``newest`` stays at the planner's
    canonical today (2026-08-13).
    """
    planner = DateWindowPlanner(today=date(2026, 8, 13))
    window = planner.plan_incremental(
        now=datetime(2026, 8, 10, 22, 30, tzinfo=UTC),
        timezone=ZoneInfo("Europe/Riga"),
    )

    assert isinstance(window, SyncDateWindow)
    assert window.oldest == date(2026, 8, 4)
    assert window.newest == date(2026, 8, 13)
