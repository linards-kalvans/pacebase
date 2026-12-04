"""Deterministic tests for the tests-only SQLite write guard."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests import conftest as root_conftest
from tests.isolation_guard import (
    DatabaseIsolationError,
    assert_database_write_allowed,
    effective_default_basetemp,
    repository_default_database_path,
    resolve_database_path,
    trusted_system_temp_roots,
    validate_basetemp,
    validate_temp_root,
)


def _missing_untrusted_path(label: str) -> Path:
    """Synthetic path truly outside trusted temp roots, guaranteed nonexistent."""
    base = Path(os.path.realpath("/var/lib/pacebase-isolation-untrusted"))
    roots = trusted_system_temp_roots()
    assert not any(base == root or base.is_relative_to(root) for root in roots)
    path = base / f"pacebase-isolation-{label}-{uuid4().hex}.db"
    assert not path.exists()
    return path


def _missing_tmp_path(label: str) -> Path:
    """Synthetic path outside the pytest basetemp but under /tmp."""
    path = Path("/tmp") / f"pacebase-isolation-{label}-{uuid4().hex}.db"
    assert not path.exists()
    return path


def test_allowed_path_inside_pytest_temp_root(tmp_path: Path, test_database_root: Path) -> None:
    target = tmp_path / "allowed.db"

    resolved = assert_database_write_allowed(target, test_database_root)

    assert resolved == target.resolve()
    assert resolved.is_relative_to(test_database_root)


def test_absolute_custom_production_path_rejected(test_database_root: Path) -> None:
    production = _missing_tmp_path("absolute")

    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        assert_database_write_allowed(production, test_database_root)

    assert not production.exists()


def test_relative_escape_rejected(test_database_root: Path) -> None:
    production = _missing_tmp_path("relative")
    relative = Path(os.path.relpath(production, Path.cwd()))

    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        assert_database_write_allowed(relative, test_database_root)


def test_symlink_alias_rejected(tmp_path: Path, test_database_root: Path) -> None:
    production = _missing_tmp_path("symlink")
    alias = tmp_path / "symlink.db"
    alias.symlink_to(production)

    assert resolve_database_path(alias) == production.resolve()
    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        assert_database_write_allowed(alias, test_database_root)


def test_hardlink_alias_rejected(tmp_path: Path, test_database_root: Path) -> None:
    original = tmp_path / "original.db"
    original.write_bytes(b"")
    alias = tmp_path / "hardlink.db"
    os.link(original, alias)

    with pytest.raises(DatabaseIsolationError, match="hardlinked"):
        assert_database_write_allowed(alias, test_database_root)


def test_in_memory_database_allowed_without_configured_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tests.isolation_guard as guard

    monkeypatch.setattr(guard, "_ALLOWED_ROOT", None)
    assert assert_database_write_allowed(":memory:") is None


def test_empty_database_name_rejected(test_database_root: Path) -> None:
    with pytest.raises(DatabaseIsolationError, match="empty-string"):
        assert_database_write_allowed("", test_database_root)


def test_file_uri_database_target_rejected(tmp_path: Path, test_database_root: Path) -> None:
    with pytest.raises(DatabaseIsolationError, match="SQLite URI"):
        assert_database_write_allowed(f"file:{tmp_path / 'uri.db'}?mode=rwc", test_database_root)


def test_memory_uri_lookalike_rejected(test_database_root: Path) -> None:
    with pytest.raises(DatabaseIsolationError, match="SQLite URI"):
        assert_database_write_allowed("file::memory:../../production.db", test_database_root)


def test_exact_memory_uris_allowed_only_with_uri_flag(test_database_root: Path) -> None:
    assert assert_database_write_allowed("file::memory:", test_database_root, uri=True) is None
    assert (
        assert_database_write_allowed("file::memory:?cache=shared", test_database_root, uri=True)
        is None
    )
    with pytest.raises(DatabaseIsolationError, match="SQLite URI"):
        assert_database_write_allowed("file::memory:", test_database_root)


def test_repository_default_database_is_outside_pytest_temp_root(
    test_database_root: Path,
) -> None:
    """Repo default is proven outside the allowed root without touching it.

    The guard rejection uses a synthetic sibling file, so the live database is
    never opened, stat'ed, or passed to ``Path.resolve()``.
    """
    default = repository_default_database_path()
    assert not default.is_relative_to(test_database_root)

    synthetic_repo_path = default.parent / f"pacebase-isolation-repo-{uuid4().hex}.db"
    assert not synthetic_repo_path.exists()
    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        assert_database_write_allowed(synthetic_repo_path, test_database_root)


def test_subprocess_does_not_inherit_test_guard() -> None:
    """Subprocesses start fresh interpreters and are outside this guard."""
    code = "import sqlite3; print(getattr(sqlite3.connect, '__module__', ''))"
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() != "tests.isolation_guard"


def test_validate_basetemp_allows_isolated_child(tmp_path: Path) -> None:
    assert validate_basetemp(tmp_path) == tmp_path.resolve()


def test_validate_basetemp_allows_nonexistent_child_with_empty_requirement(
    tmp_path: Path,
) -> None:
    basetemp = tmp_path / "new-pytest-tmp"
    assert validate_basetemp(basetemp, require_empty=True) == basetemp.resolve()


def test_validate_basetemp_rejects_nonempty_existing_directory(tmp_path: Path) -> None:
    basetemp = tmp_path / "existing-pytest-tmp"
    basetemp.mkdir()
    (basetemp / "keep.db").write_bytes(b"")

    with pytest.raises(DatabaseIsolationError, match="already contains data"):
        validate_basetemp(basetemp, require_empty=True)


def test_validate_basetemp_rejects_trusted_root_itself() -> None:
    roots = trusted_system_temp_roots()
    assert roots, "test environment must expose a trusted system temp root"
    with pytest.raises(DatabaseIsolationError, match="outside trusted system temp"):
        validate_basetemp(roots[0])


def test_validate_basetemp_rejects_untrusted_synthetic_path() -> None:
    unsafe = _missing_untrusted_path("basetemp")
    with pytest.raises(DatabaseIsolationError, match="outside trusted system temp"):
        validate_basetemp(unsafe)


def test_validate_basetemp_allows_descendant_of_tmp_cwd(tmp_path: Path) -> None:
    cwd = tmp_path / "cwd"
    repository = tmp_path / "repository"
    basetemp = cwd / "pytest-tmp"

    resolved = validate_basetemp(
        basetemp,
        repository_root=repository,
        working_directory=cwd,
    )

    assert resolved == basetemp.resolve()


def test_validate_basetemp_rejects_checkout_under_tmp(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    basetemp = checkout / ".pytest-tmp"
    with pytest.raises(DatabaseIsolationError, match="protected path"):
        validate_basetemp(
            basetemp,
            repository_root=checkout,
            working_directory=checkout,
        )


def test_validate_basetemp_rejects_ancestor_of_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    with pytest.raises(DatabaseIsolationError, match="protected path"):
        validate_basetemp(
            tmp_path,
            repository_root=checkout,
            working_directory=tmp_path / "work",
        )


def test_validate_basetemp_rejects_symlink_to_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(checkout)
    with pytest.raises(DatabaseIsolationError, match="protected path"):
        validate_basetemp(
            alias,
            repository_root=checkout,
            working_directory=tmp_path / "work",
        )


def test_validate_basetemp_rejects_ancestor_of_configured_database(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    live_database = data_dir / "pacebase.db"
    with pytest.raises(DatabaseIsolationError, match="protected path"):
        validate_basetemp(
            data_dir,
            repository_root=tmp_path / "repository",
            working_directory=tmp_path / "work",
            protected_database=live_database,
        )


def test_validate_basetemp_rejects_cwd_itself(tmp_path: Path) -> None:
    cwd = tmp_path / "cwd"
    with pytest.raises(DatabaseIsolationError, match="current working directory"):
        validate_basetemp(
            cwd,
            repository_root=tmp_path / "repository",
            working_directory=cwd,
        )


def test_default_basetemp_container_inside_checkout_rejected(tmp_path: Path) -> None:
    temp_root = tmp_path / "temp-root"
    default_container = effective_default_basetemp(temp_root)

    with pytest.raises(DatabaseIsolationError, match="protected path"):
        validate_basetemp(
            default_container,
            repository_root=temp_root,
            working_directory=tmp_path / "work",
        )


def test_validate_temp_root_rejects_untrusted_synthetic_path() -> None:
    unsafe = _missing_untrusted_path("temp-root")
    with pytest.raises(DatabaseIsolationError, match="temp root"):
        validate_temp_root(unsafe)


def test_pytest_configure_rejects_unsafe_basetemp_before_use() -> None:
    unsafe = _missing_untrusted_path("configure")
    config = SimpleNamespace(option=SimpleNamespace(basetemp=str(unsafe)))

    with pytest.raises(pytest.UsageError, match="outside trusted system temp"):
        root_conftest.pytest_configure(config)


def test_pytest_configure_rejects_trusted_nonempty_basetemp(tmp_path: Path) -> None:
    basetemp = tmp_path / "trusted-nonempty"
    basetemp.mkdir()
    (basetemp / "existing.db").write_bytes(b"")
    config = SimpleNamespace(option=SimpleNamespace(basetemp=str(basetemp)))

    with pytest.raises(pytest.UsageError, match="already contains data"):
        root_conftest.pytest_configure(config)


def test_pytest_configure_rejects_configured_database_overlap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    basetemp = tmp_path / "trusted-db-overlap"
    live_database = basetemp / "live.db"
    monkeypatch.setenv("PACEBASE_DATABASE_PATH", str(live_database))
    config = SimpleNamespace(option=SimpleNamespace(basetemp=str(basetemp)))

    with pytest.raises(pytest.UsageError, match="protected path"):
        root_conftest.pytest_configure(config)
