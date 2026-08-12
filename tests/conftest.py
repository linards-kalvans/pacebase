"""Shared test fixtures — no production imports.

Unit tests must collect even when the pacebase package is absent.
Integration fixtures that need adapters live in tests/integration/conftest.py.
"""

from pathlib import Path

import pytest


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A temporary path for an isolated SQLite database."""
    return tmp_path / "test.db"
