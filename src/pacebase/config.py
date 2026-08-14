"""Environment-based configuration with secret redaction.

Loads ``INTERVALS_API_KEY`` and other settings from process environment
or an optional local ``.env`` file (gitignored). Secrets are never
included in repr or in raised errors.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from pacebase.domain.errors import ConfigurationError

DEFAULT_BASE_URL = "https://intervals.icu/api/v1"
DEFAULT_DATABASE_PATH = "./pacebase.db"
DEFAULT_TIMEZONE = "UTC"
DEFAULT_LOG_LEVEL = "INFO"

# Variables whose values must never be exposed.
_SECRET_KEYS = frozenset({"INTERVALS_API_KEY"})


@dataclass(frozen=True, kw_only=True)
class Settings:
    """Validated configuration values."""

    intervals_api_key: str
    intervals_api_base_url: str
    database_path: Path
    timezone: ZoneInfo
    log_level: str
    bootstrap_oldest: date | None = None

    def __repr__(self) -> str:
        """Custom repr that hides the API key value."""
        return (
            f"Settings(intervals_api_key='***', "
            f"intervals_api_base_url={self.intervals_api_base_url!r}, "
            f"database_path={self.database_path!r}, "
            f"timezone={self.timezone!r}, "
            f"bootstrap_oldest={self.bootstrap_oldest.isoformat() if self.bootstrap_oldest else None!r}, "
            f"log_level={self.log_level!r})"
        )


def _parse_bootstrap_oldest(raw: str) -> date | None:
    """Parse ``PACEBASE_BOOTSTRAP_OLDEST`` as a strict ISO calendar date."""
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ConfigurationError(f"PACEBASE_BOOTSTRAP_OLDEST must be YYYY-MM-DD: {raw!r}") from exc


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Load and validate settings.

    When ``env`` is provided, it is used instead of ``os.environ``. This
    lets tests inject deterministic values without polluting the
    process environment. ``.env`` is read once via ``python-dotenv``;
    any secrets remain invisible to repr and exception messages.
    """
    load_dotenv(override=False)

    source: Mapping[str, str]
    if env is not None:
        source = env
    else:
        source = os.environ

    raw_key = source.get("INTERVALS_API_KEY", "").strip()
    if not raw_key:
        raise ConfigurationError("INTERVALS_API_KEY is required and must be non-empty")

    base_url = source.get("INTERVALS_API_BASE_URL", "").strip() or DEFAULT_BASE_URL

    db_raw = source.get("PACEBASE_DATABASE_PATH", "").strip() or DEFAULT_DATABASE_PATH
    database_path = Path(db_raw)

    tz_raw = source.get("PACEBASE_TIMEZONE", "").strip() or DEFAULT_TIMEZONE
    try:
        timezone = ZoneInfo(tz_raw)
    except ZoneInfoNotFoundError as exc:
        raise ConfigurationError(
            f"PACEBASE_TIMEZONE is not a valid IANA timezone: {tz_raw!r}"
        ) from exc

    bootstrap_raw = source.get("PACEBASE_BOOTSTRAP_OLDEST", "").strip()
    bootstrap_oldest: date | None = (
        _parse_bootstrap_oldest(bootstrap_raw) if bootstrap_raw else None
    )

    log_level = source.get("PACEBASE_LOG_LEVEL", "").strip().upper() or DEFAULT_LOG_LEVEL

    return Settings(
        intervals_api_key=raw_key,
        intervals_api_base_url=base_url,
        database_path=database_path,
        timezone=timezone,
        log_level=log_level,
        bootstrap_oldest=bootstrap_oldest,
    )


def _redact(message: str, env: Mapping[str, str]) -> str:
    """Best-effort redaction helper (not currently needed)."""
    redacted = message
    for key in _SECRET_KEYS:
        value = env.get(key)
        if value:
            redacted = redacted.replace(value, "***")
    return redacted
