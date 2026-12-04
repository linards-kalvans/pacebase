"""Tests-only guard for SQLite database writes.

The production default database path is ``./pacebase.db`` in the checkout.
The designated test database root is the pytest-managed session temp tree
(``tmp_path`` and friends live under ``tmp_path_factory.getbasetemp()``).

This module is deliberately free of ``pacebase`` imports so the guard can be
used from the root conftest before the package is importable.

Guarded entry points are module-attribute ``sqlite3.connect``,
``sqlite3.Connection``, their ``sqlite3.dbapi2`` aliases, and
``aiosqlite.connect``. Pre-bound references (for example
``from sqlite3 import connect`` or ``from sqlite3 import Connection`` captured
before installation) and subprocesses are outside this in-process patch.
"""

from __future__ import annotations

import getpass
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

_MEMORY_DATABASES = frozenset({":memory:"})
# Exact SQLite URI forms that are guaranteed to stay in memory. Any other
# ``file:`` string is rejected, regardless of the caller's ``uri`` flag.
_MEMORY_DATABASE_URIS = frozenset(
    {
        "file::memory:",
        "file::memory:?cache=shared",
    }
)
_SQLITE_FACTORY_POSITIONAL_INDEX = 4
_SQLITE_URI_POSITIONAL_INDEX = 6

_TRUSTED_TEMP_ROOT_CANDIDATES = (Path("/tmp"), Path("/var/tmp"))
_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

_ALLOWED_ROOT: Path | None = None


class DatabaseIsolationError(AssertionError):
    """Raised when a test tries to write a database outside pytest temp dirs."""


def configure_allowed_root(root: Path) -> Path:
    """Record the pytest-managed root that may contain test databases."""
    global _ALLOWED_ROOT
    _ALLOWED_ROOT = Path(os.path.realpath(root))
    return _ALLOWED_ROOT


def configured_allowed_root() -> Path:
    """Return the configured root, failing loudly if it was never installed."""
    if _ALLOWED_ROOT is None:
        raise DatabaseIsolationError(
            "test database isolation root is not configured; "
            "the pytest session fixture must run before database access"
        )
    return _ALLOWED_ROOT


def trusted_system_temp_roots() -> tuple[Path, ...]:
    """Return hard-coded system temp roots, independent of ``TMPDIR``.

    A user can point ``TMPDIR`` anywhere, so it cannot authorize pytest to
    delete a directory. Only conventional system temp locations are trusted.
    """
    roots: list[Path] = []
    for candidate in _TRUSTED_TEMP_ROOT_CANDIDATES:
        resolved = Path(os.path.realpath(candidate))
        if resolved.is_dir():
            roots.append(resolved)
    return tuple(dict.fromkeys(roots))


def validate_temp_root(temp_root: Path) -> Path:
    """Require the effective pytest temp root to sit under a trusted root."""
    resolved = Path(os.path.realpath(temp_root))
    roots = trusted_system_temp_roots()
    if not any(resolved == root or resolved.is_relative_to(root) for root in roots):
        raise DatabaseIsolationError(
            "refusing unsafe pytest temp root outside trusted system temp "
            f"directories {roots}: {resolved}"
        )
    return resolved


def validate_basetemp(
    basetemp: Path,
    *,
    repository_root: Path | None = None,
    working_directory: Path | None = None,
    protected_database: Path | None = None,
    require_empty: bool = False,
) -> Path:
    """Reject a ``--basetemp`` pytest may delete before any fixture runs.

    Pytest removes the configured basetemp in ``TempPathFactory.getbasetemp``
    before session fixtures execute. This check must therefore run from an
    early ``pytest_configure`` hook. The configured path must be a strict child
    of a trusted system temp root. It may not equal or overlap the repository,
    the configured live database, or be an ancestor of the current working
    directory. A descendant of a trusted temp working directory is allowed.

    ``require_empty`` protects existing user data that is not visible in the
    process environment (for example a database path configured only in
    ``.env``): a user-supplied basetemp must not already contain entries.
    """
    resolved = Path(os.path.realpath(basetemp))
    roots = trusted_system_temp_roots()
    if not roots:
        raise DatabaseIsolationError("no trusted system temp root is available")
    if not any(resolved != root and resolved.is_relative_to(root) for root in roots):
        raise DatabaseIsolationError(
            f"refusing unsafe --basetemp outside trusted system temp roots {roots}: {resolved}"
        )

    if require_empty and resolved.exists() and (not resolved.is_dir() or any(resolved.iterdir())):
        raise DatabaseIsolationError(f"refusing --basetemp that already contains data: {resolved}")

    repository = Path(os.path.realpath(repository_root or _REPOSITORY_ROOT))
    protected_paths = [repository]
    if protected_database is not None:
        protected_paths.append(Path(os.path.realpath(protected_database)))
    for protected in protected_paths:
        if (
            resolved == protected
            or resolved.is_relative_to(protected)
            or protected.is_relative_to(resolved)
        ):
            raise DatabaseIsolationError(
                f"refusing --basetemp that overlaps a protected path: "
                f"{resolved} (protected {protected})"
            )

    working = Path(os.path.realpath(working_directory or Path.cwd()))
    if resolved == working or working.is_relative_to(resolved):
        raise DatabaseIsolationError(
            f"refusing --basetemp that would delete the current working directory: "
            f"{resolved} (cwd {working})"
        )
    return resolved


def repository_default_database_path() -> Path:
    """Return the repository's production default without touching the file."""
    return _REPOSITORY_ROOT / "pacebase.db"


def configured_database_path() -> Path | None:
    """Return the configured live database path without opening or stat'ing it."""
    raw = os.environ.get("PACEBASE_DATABASE_PATH", "").strip()
    if not raw:
        return None
    target = Path(raw).expanduser()
    if not target.is_absolute():
        target = Path.cwd() / target
    return target


def effective_temp_root() -> Path:
    """Mirror pytest's temp-root selection so it can be validated early."""
    from_env = os.environ.get("PYTEST_DEBUG_TEMPROOT")
    return Path(from_env or tempfile.gettempdir())


def effective_default_basetemp(temp_root: Path | None = None) -> Path:
    """Approximate pytest's default basetemp container for early validation.

    Pytest creates numbered directories under this container and removes old
    numbered children according to its retention policy; it does not remove
    the container itself. Validating the container too prevents a checkout or
    live database from being nested where retention can delete it.
    """
    root = Path(os.path.realpath(temp_root or effective_temp_root()))
    try:
        user = getpass.getuser()
    except KeyError, OSError:
        user = "unknown"
    return root / f"pytest-of-{user}"


def resolve_database_path(
    database: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    *,
    uri: bool = False,
) -> Path | None:
    """Resolve a connect() target, or return ``None`` for in-memory databases.

    ``:memory:`` cannot mutate a persistent file and is allowed before the
    pytest root is configured. Exact memory URI forms are allowed only when
    SQLite URI handling is enabled. Empty string is rejected because SQLite
    would create a temporary on-disk database. Relative paths resolve against
    the current working directory. Symlinks are followed, so an alias in a
    temporary directory that points at a production path is treated as that
    production path.
    """
    raw = os.fsdecode(os.fspath(database))
    if raw == "":
        raise DatabaseIsolationError(
            "refusing empty-string SQLite database name during tests; "
            "SQLite would create a temporary on-disk database"
        )
    if raw in _MEMORY_DATABASES or (uri and raw in _MEMORY_DATABASE_URIS):
        return None
    if raw.lower().startswith("file:"):
        raise DatabaseIsolationError(f"refusing SQLite URI database targets during tests: {raw}")

    target = Path(raw).expanduser()
    if not target.is_absolute():
        target = Path.cwd() / target
    return target.resolve()


def assert_database_write_allowed(
    database: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    allowed_root: Path | None = None,
    *,
    uri: bool = False,
) -> Path | None:
    """Validate one database write target before a connection is opened.

    Returns the resolved target (``None`` for in-memory databases). Raises
    ``DatabaseIsolationError`` when the target:

    - resolves outside the pytest-managed temporary root, including absolute
      production paths, relative escapes, and symlink aliases;
    - is a multiply-linked file, which catches hardlink aliases that path
      resolution cannot distinguish from the original file.
    """
    target = resolve_database_path(database, uri=uri)
    if target is None:
        # Memory databases need no configured root; this matters when guards
        # are installed in pytest_configure before the basetemp fixture runs.
        return None

    root = Path(os.path.realpath(allowed_root or configured_allowed_root()))
    if not target.is_relative_to(root):
        raise DatabaseIsolationError(
            "refusing to open a test database outside pytest temporary "
            f"directories: {target} (allowed root {root})"
        )

    if target.exists() and target.stat().st_nlink > 1:
        raise DatabaseIsolationError(f"refusing to open a hardlinked test database alias: {target}")
    return target


def guard_connect(
    real_connect: Callable[..., Any],
    allowed_root: Path | None = None,
    *,
    default_factory: Any | None = None,
) -> Callable[..., Any]:
    """Wrap ``sqlite3.connect``/``aiosqlite.connect`` with the write guard.

    ``default_factory`` keeps ``isinstance(sqlite3.connect(...), sqlite3.Connection)``
    true after the module-level Connection class is replaced. An explicit
    ``factory=`` keyword from the caller is always preserved.
    """

    def connect(
        database: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if "uri" in kwargs:
            uri_enabled = bool(kwargs["uri"])
        elif len(args) > _SQLITE_URI_POSITIONAL_INDEX:
            uri_enabled = bool(args[_SQLITE_URI_POSITIONAL_INDEX])
        else:
            uri_enabled = False
        assert_database_write_allowed(database, allowed_root, uri=uri_enabled)
        has_positional_factory = len(args) > _SQLITE_FACTORY_POSITIONAL_INDEX
        if default_factory is not None and "factory" not in kwargs and not has_positional_factory:
            kwargs["factory"] = default_factory
        return real_connect(database, *args, **kwargs)

    return connect


def guard_connection_type(real_connection_type: Any, allowed_root: Path | None = None) -> Any:
    """Wrap direct ``sqlite3.Connection(...)`` construction with the guard."""

    class GuardedConnection(real_connection_type):  # type: ignore[misc, valid-type]
        def __init__(
            self,
            database: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            *args: Any,
            **kwargs: Any,
        ) -> None:
            assert_database_write_allowed(
                database,
                allowed_root,
                uri=bool(kwargs.get("uri", False)),
            )
            super().__init__(database, *args, **kwargs)

    GuardedConnection.__name__ = getattr(real_connection_type, "__name__", "Connection")
    GuardedConnection.__qualname__ = GuardedConnection.__name__
    return GuardedConnection
