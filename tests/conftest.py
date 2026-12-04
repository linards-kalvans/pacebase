"""Shared test fixtures — no production imports.

Unit tests must collect even when the pacebase package is absent.
Integration fixtures that need adapters live in tests/integration/conftest.py.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

# Tests must never read a developer's real .env or real credentials.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ["INTERVALS_API_KEY"] = "test-dummy-key"
os.environ.setdefault("PACEBASE_TIMEZONE", "UTC")


@pytest.fixture(scope="session", autouse=True)
def _isolate_working_directory(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Path]:
    """Run the whole session from a temporary working directory.

    Even if a test deletes ``PACEBASE_DATABASE_PATH``, the production
    relative default (``./pacebase.db``) then resolves inside this
    directory instead of the repository (and its live database).
    """
    original = Path.cwd()
    isolated = tmp_path_factory.mktemp("cwd")
    os.chdir(isolated)
    try:
        yield isolated
    finally:
        os.chdir(original)


@pytest.fixture(autouse=True)
def _isolate_default_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect the default database path to a per-test temporary file.

    Production configuration falls back to ``./pacebase.db`` — the
    developer's live database — when ``PACEBASE_DATABASE_PATH`` is unset.
    Any test that drives the real composition root (``main(["serve"])``,
    ``build_runtime()``, ...) would migrate and write that live database.
    Autouse fixtures run before test bodies and non-autouse fixtures, so a
    test that sets its own ``PACEBASE_DATABASE_PATH`` still wins.
    """
    monkeypatch.setenv("PACEBASE_DATABASE_PATH", str(tmp_path / "pacebase-test.db"))


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A temporary path for an isolated SQLite database."""
    return tmp_path / "test.db"
