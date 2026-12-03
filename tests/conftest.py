"""Shared test fixtures — no production imports.

Unit tests must collect even when the pacebase package is absent.
Integration fixtures that need adapters live in tests/integration/conftest.py.
"""

import os
from pathlib import Path

import pytest

# Tests must never read a developer's real .env or real credentials.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ["INTERVALS_API_KEY"] = "test-dummy-key"
os.environ.setdefault("PACEBASE_TIMEZONE", "UTC")


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A temporary path for an isolated SQLite database."""
    return tmp_path / "test.db"
