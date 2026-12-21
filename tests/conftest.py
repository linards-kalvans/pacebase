"""Shared test fixtures — no production imports.

Unit tests must collect even when the pacebase package is absent.
Integration fixtures that need adapters live in tests/integration/conftest.py.
"""

import os
import sqlite3
import sqlite3.dbapi2 as sqlite3_dbapi2
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.isolation_guard import (
    DatabaseIsolationError,
    configure_allowed_root,
    configured_database_path,
    effective_default_basetemp,
    effective_temp_root,
    guard_connect,
    guard_connection_type,
    validate_basetemp,
    validate_temp_root,
)

# Tests must never read a developer's real .env or real credentials.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ["PACEBASE_SOURCE"] = "intervals"
os.environ.pop("GARMIN_PERSONAL_API_KEY", None)
os.environ["INTERVALS_API_KEY"] = "test-dummy-key"
os.environ.setdefault("PACEBASE_TIMEZONE", "UTC")


def pytest_configure(config: pytest.Config) -> None:
    """Reject dangerous pytest temp configuration before pytest deletes it.

    ``TempPathFactory.getbasetemp`` removes a user-supplied ``--basetemp``
    before session fixtures run, so validation must happen in this early hook.

    Trusted roots are deliberately hard-coded (Linux-first) rather than derived
    from ``TMPDIR``. That can reject otherwise valid custom temp roots; the
    safe response is to add the root explicitly in ``isolation_guard`` rather
    than weaken ``--basetemp`` deletion protection. A non-empty user-supplied
    basetemp is rejected so a database path present only in ``.env`` (and
    therefore invisible to this early hook) cannot be deleted.
    """
    try:
        configured_basetemp = config.option.basetemp
        protected_database = configured_database_path()
        if configured_basetemp is not None:
            validate_basetemp(
                Path(os.path.abspath(str(configured_basetemp))),
                protected_database=protected_database,
                require_empty=True,
            )
        else:
            temp_root = validate_temp_root(effective_temp_root())
            validate_basetemp(
                effective_default_basetemp(temp_root),
                protected_database=protected_database,
            )
    except DatabaseIsolationError as exc:
        raise pytest.UsageError(str(exc)) from exc

    _install_sqlite_guards(config)


def _install_sqlite_guards(config: pytest.Config) -> None:
    """Patch SQLite before collection imports ``aiosqlite``.

    Guarded in-process entry points: ``sqlite3.connect``,
    ``sqlite3.dbapi2.connect``, ``sqlite3.Connection``,
    ``sqlite3.dbapi2.Connection`` and ``aiosqlite.connect``. This covers direct
    module-attribute construction as well as ``open_database`` and
    ``build_runtime``.

    Not covered: references bound before this hook runs (for example
    ``from sqlite3 import connect`` or ``from sqlite3 import Connection``),
    subprocesses started by tests, and other SQLite bindings. Those are
    residual bypasses, not universal isolation.
    """
    monkeypatch = pytest.MonkeyPatch()
    # Register cleanup before imports or further patches so a failure cannot
    # leave the process partially patched.
    config.add_cleanup(monkeypatch.undo)

    real_sqlite_connect = sqlite3.connect
    real_sqlite_connection = sqlite3.Connection
    real_dbapi2_connect = sqlite3_dbapi2.connect

    # One class backs both module aliases; connect defaults to it so
    # ``isinstance(sqlite3.connect(...), sqlite3.Connection)`` stays true.
    guarded_connection = guard_connection_type(real_sqlite_connection)
    monkeypatch.setattr(
        sqlite3,
        "connect",
        guard_connect(real_sqlite_connect, default_factory=guarded_connection),
    )
    monkeypatch.setattr(sqlite3, "Connection", guarded_connection)
    monkeypatch.setattr(sqlite3_dbapi2, "Connection", guarded_connection)
    if sqlite3_dbapi2.connect is not sqlite3.connect:
        monkeypatch.setattr(
            sqlite3_dbapi2,
            "connect",
            guard_connect(real_dbapi2_connect, default_factory=guarded_connection),
        )

    import aiosqlite

    monkeypatch.setattr(aiosqlite, "connect", guard_connect(aiosqlite.connect))


@pytest.fixture(scope="session", autouse=True)
def test_database_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Allowed root for the guarded in-process SQLite entry points."""
    root = tmp_path_factory.getbasetemp().resolve()
    return configure_allowed_root(root)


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
