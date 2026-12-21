"""Unit tests for configuration (Task 1).

Covers:
- Missing INTERVALS_API_KEY → ConfigurationError
- Secrets never in repr/errors
- Optional .env reading
- All five supported env vars
- Default values
"""

import dataclasses
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from pacebase.config import (  # type: ignore[import-untyped]
    ConfigurationError,
    load_settings,
)

# ---------------------------------------------------------------------------
# Mandatory key
# ---------------------------------------------------------------------------


def test_load_settings_rejects_missing_api_key() -> None:
    """Missing INTERVALS_API_KEY must raise ConfigurationError mentioning the var name.

    Uses an explicit empty ``env`` mapping so the assertion is independent
    of any values that might leak in from ``os.environ`` or a local
    ``.env`` file via ``load_dotenv``.
    """
    with pytest.raises(ConfigurationError, match="INTERVALS_API_KEY"):
        load_settings(env={})


def test_load_settings_rejects_empty_api_key() -> None:
    """Empty INTERVALS_API_KEY must raise ConfigurationError."""
    with pytest.raises(ConfigurationError, match="INTERVALS_API_KEY"):
        load_settings(env={"INTERVALS_API_KEY": ""})


def test_test_suite_disables_dotenv_and_uses_dummy_credentials() -> None:
    """Tests must not read a developer's real .env or real API key."""
    assert os.environ["PYTHON_DOTENV_DISABLED"] == "1"
    assert os.environ["INTERVALS_API_KEY"] == "test-dummy-key"
    settings = load_settings()
    assert settings.intervals_api_key == "test-dummy-key"


# ---------------------------------------------------------------------------
# Secret safety
# ---------------------------------------------------------------------------


def test_settings_repr_never_prints_api_key() -> None:
    """Settings.__repr__ must not include the secret value."""
    settings = load_settings(env={"INTERVALS_API_KEY": "sk-test-secret-value-12345"})
    rep = repr(settings)
    assert "sk-test-secret-value-12345" not in rep


def test_configuration_error_never_includes_secret() -> None:
    """Errors during settings load must never include the key value."""
    with pytest.raises(ConfigurationError) as exc_info:
        load_settings(env={"INTERVALS_API_KEY": "s3cr3t!", "PACEBASE_TIMEZONE": "Mars/Nowhere"})
    assert "s3cr3t!" not in str(exc_info.value)
    assert "s3cr3t!" not in repr(exc_info.value)


# ---------------------------------------------------------------------------
# Full input coverage
# ---------------------------------------------------------------------------


def test_load_settings_reads_all_env_variables() -> None:
    """All five recognised env vars are mapped to Settings fields."""
    settings = load_settings(
        env={
            "INTERVALS_API_KEY": "key-1",
            "PACEBASE_TIMEZONE": "Europe/Riga",
            "INTERVALS_API_BASE_URL": "https://custom.example.com/v1",
            "PACEBASE_DATABASE_PATH": "/tmp/custom.db",
            "PACEBASE_LOG_LEVEL": "DEBUG",
        }
    )
    assert settings.intervals_api_key == "key-1"
    assert settings.timezone == ZoneInfo("Europe/Riga")
    assert settings.intervals_api_base_url == "https://custom.example.com/v1"
    assert settings.database_path == Path("/tmp/custom.db")
    assert settings.log_level == "DEBUG"


# ---------------------------------------------------------------------------
# Default values
# ---------------------------------------------------------------------------


def test_load_settings_uses_defaults_when_env_not_set() -> None:
    """Optional settings fall back to documented defaults."""
    settings = load_settings(env={"INTERVALS_API_KEY": "key-1", "PACEBASE_TIMEZONE": "UTC"})
    assert settings.intervals_api_base_url == "https://intervals.icu/api/v1"
    assert settings.database_path == Path("pacebase.db")
    assert settings.log_level == "INFO"


def test_load_settings_default_timezone_is_utc() -> None:
    """PACEBASE_TIMEZONE defaults to UTC when not provided."""
    settings = load_settings(env={"INTERVALS_API_KEY": "key-1"})
    assert settings.timezone == ZoneInfo("UTC")


# ---------------------------------------------------------------------------
# Frozen / immutability
# ---------------------------------------------------------------------------


def test_settings_is_frozen_dataclass() -> None:
    """Settings must be immutable."""
    settings = load_settings(env={"INTERVALS_API_KEY": "key-1"})
    with pytest.raises(dataclasses.FrozenInstanceError):
        settings.log_level = "changed"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Generic HRV type configuration
# ---------------------------------------------------------------------------


def test_generic_hrv_type_defaults_to_none() -> None:
    """Unset PACEBASE_GENERIC_HRV_TYPE keeps generic HRV values untyped."""
    settings = load_settings(env={"INTERVALS_API_KEY": "key-1"})
    assert settings.generic_hrv_type is None


def test_generic_hrv_type_blank_is_none() -> None:
    """A blank PACEBASE_GENERIC_HRV_TYPE behaves like unset."""
    settings = load_settings(env={"INTERVALS_API_KEY": "key-1", "PACEBASE_GENERIC_HRV_TYPE": "   "})
    assert settings.generic_hrv_type is None


@pytest.mark.parametrize("raw", ["sdnn", "rmssd", "SDNN", "  Rmssd  "])
def test_generic_hrv_type_accepts_known_types(raw: str) -> None:
    """Known HRV types are accepted and normalised to lowercase."""
    settings = load_settings(env={"INTERVALS_API_KEY": "key-1", "PACEBASE_GENERIC_HRV_TYPE": raw})
    assert settings.generic_hrv_type == raw.strip().lower()


def test_generic_hrv_type_rejects_unknown_value() -> None:
    """Unknown HRV types fail configuration rather than mislabeling data."""
    with pytest.raises(ConfigurationError, match="PACEBASE_GENERIC_HRV_TYPE"):
        load_settings(env={"INTERVALS_API_KEY": "key-1", "PACEBASE_GENERIC_HRV_TYPE": "pnn50"})


def test_generic_hrv_type_error_never_includes_secret() -> None:
    """Invalid HRV type errors must not leak the API key."""
    with pytest.raises(ConfigurationError) as exc_info:
        load_settings(
            env={
                "INTERVALS_API_KEY": "s3cr3t-hrv!",
                "PACEBASE_GENERIC_HRV_TYPE": "not-a-type",
            }
        )
    assert "s3cr3t-hrv!" not in str(exc_info.value)
    assert "s3cr3t-hrv!" not in repr(exc_info.value)
