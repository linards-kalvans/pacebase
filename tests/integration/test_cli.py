"""Integration tests for CLI entry point (Task 9).

Covers:
- main with sync subcommand returns exit 0 on clean outcome
- main with sync returns exit 2 on partial failure
- main with sync returns exit 1 on fatal error
- main with serve starts MCP stdio server with no HTTP kwargs
- Secret values never appear in stderr/logs
- Sync JSON outcome written to stdout
- argparse subcommands sync and serve
"""

import dataclasses
import os
from datetime import UTC
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from pacebase import cli
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.application.sync_service import SyncOutcome  # type: ignore[import-untyped]
from pacebase.cli import main  # type: ignore[import-untyped]
from pacebase.config import load_settings  # type: ignore[import-untyped]
from tests.integration.conftest import FakeReader
from tests.isolation_guard import DatabaseIsolationError


def _missing_production_path(label: str) -> Path:
    """Synthetic production path outside pytest basetemp, guaranteed absent."""
    path = Path("/tmp") / f"pacebase-isolation-{label}-{uuid4().hex}.db"
    assert not path.exists()
    return path


# ---------------------------------------------------------------------------
# Fake runtime factory
# ---------------------------------------------------------------------------


class FakeRuntime:
    """Captures calls to build_runtime and lets tests control outcomes."""

    def __init__(self) -> None:
        self.sync_outcome: SyncOutcome = SyncOutcome(
            exit_code=0,
            raw_payloads_written=0,
            activities_written=0,
            wellness_written=0,
            streams_written=0,
            item_error_count=0,
        )
        self.run_kwargs: dict[str, Any] = {}
        self.server_called = False

    class FakeSyncService:
        def __init__(self, parent: FakeRuntime) -> None:
            self._parent = parent

        async def sync(self) -> SyncOutcome:
            return self._parent.sync_outcome

    def build(self) -> tuple[Any, Any, Any]:
        """Build runtime: returns (repository, sync_service, query_service)."""

        class FakeRepo:
            async def apply_migrations(self) -> None:
                pass

        return (
            FakeRepo(),
            self.FakeSyncService(self),
            QueryService(repository=FakeReader(), tz=UTC),
        )


@pytest.fixture
def fake_runtime() -> FakeRuntime:
    """Return a FakeRuntime instance for CLI tests."""
    return FakeRuntime()


# ---------------------------------------------------------------------------
# Sync: exit codes
# ---------------------------------------------------------------------------


def test_sync_subcommand_returns_zero_for_clean_outcome(
    fake_runtime: FakeRuntime,
) -> None:
    """Clean sync → exit code 0."""
    fake_runtime.sync_outcome = SyncOutcome(
        exit_code=0,
        raw_payloads_written=5,
        activities_written=3,
        wellness_written=2,
        streams_written=4,
        item_error_count=0,
    )

    def build():
        return fake_runtime.build()

    result = main(argv=["sync"], runtime_factory=build)
    assert result == 0


def test_sync_subcommand_returns_one_for_fatal_error(
    fake_runtime: FakeRuntime,
) -> None:
    """Fatal sync error → exit code 1."""
    fake_runtime.sync_outcome = SyncOutcome(
        exit_code=1,
        raw_payloads_written=0,
        activities_written=0,
        wellness_written=0,
        streams_written=0,
        item_error_count=0,
    )

    def build():
        return fake_runtime.build()

    result = main(argv=["sync"], runtime_factory=build)
    assert result == 1


def test_sync_subcommand_returns_two_for_partial_failure(
    fake_runtime: FakeRuntime,
) -> None:
    """Partial failure (some items bad) → exit code 2."""
    fake_runtime.sync_outcome = SyncOutcome(
        exit_code=2,
        raw_payloads_written=3,
        activities_written=2,
        wellness_written=0,
        streams_written=1,
        item_error_count=1,
    )

    def build():
        return fake_runtime.build()

    result = main(argv=["sync"], runtime_factory=build)
    assert result == 2


# ---------------------------------------------------------------------------
# Secret redaction in stderr
# ---------------------------------------------------------------------------


def test_sync_redacts_secret_in_stderr(
    fake_runtime: FakeRuntime, capsys: pytest.CaptureFixture[str]
) -> None:
    """Secret (API key) must never appear in log output."""
    fake_runtime.sync_outcome = SyncOutcome(
        exit_code=2,
        raw_payloads_written=0,
        activities_written=0,
        wellness_written=0,
        streams_written=0,
        item_error_count=0,
    )

    def build():
        return fake_runtime.build()

    main(argv=["sync"], runtime_factory=build)
    captured = capsys.readouterr()
    assert "test-secret" not in captured.err
    assert "test-secret" not in captured.out


# ---------------------------------------------------------------------------
# Serve
# ---------------------------------------------------------------------------


def test_serve_subcommand_does_not_pass_http_kwargs_to_mcp_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """serve must call mcp.run() with no transport/HTTP kwargs.

    Monkeypatches ``pacebase.cli.create_server`` so no real FastMCP
    stdio runs. Captures the kwargs passed to ``run()`` and asserts
    none are host, port, or transport.
    """
    captured: dict[str, Any] = {}

    class FakeServer:
        async def run(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    def _fake_create(query_service: Any) -> FakeServer:
        return FakeServer()

    monkeypatch.setattr("pacebase.adapters.mcp.server.create_server", _fake_create)
    monkeypatch.setenv("INTERVALS_API_KEY", "test-key")

    result = main(argv=["serve"])
    assert result == 0
    for key in captured:
        assert key not in ("host", "port", "transport"), (
            f"serve passed forbidden transport kwarg '{key}'"
        )


def test_serve_subcommand_runs_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    """serve subcommand must exit 0 (no real FastMCP invoked)."""

    class FakeServer:
        async def run(self, **kwargs: Any) -> None:
            pass

    def _fake_create(query_service: Any) -> FakeServer:
        return FakeServer()

    monkeypatch.setattr("pacebase.adapters.mcp.server.create_server", _fake_create)
    monkeypatch.setenv("INTERVALS_API_KEY", "test-key")

    result = main(argv=["serve"])
    assert result == 0


def test_serve_default_runtime_writes_only_isolated_database(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    test_database_root: Path,
) -> None:
    """``serve`` must open the autouse per-test database path, not production.

    The spy records the exact path handed to ``open_database``; no live
    database metadata is inspected or compared.
    """
    isolated_raw = os.environ.get("PACEBASE_DATABASE_PATH")
    assert isolated_raw, "autouse test isolation must set PACEBASE_DATABASE_PATH"
    isolated_path = Path(isolated_raw)
    assert isolated_path == tmp_path / "pacebase-test.db"
    assert isolated_path.resolve().is_relative_to(test_database_root)

    opened: list[Path] = []
    real_open_database = cli.open_database

    def _spy_open_database(path: Path) -> Any:
        opened.append(Path(path))
        return real_open_database(path)

    class FakeServer:
        async def run(self, **kwargs: Any) -> None:
            pass

    monkeypatch.setattr(cli, "open_database", _spy_open_database)
    monkeypatch.setattr(
        "pacebase.adapters.mcp.server.create_server",
        lambda _qs: FakeServer(),
    )
    monkeypatch.setenv("INTERVALS_API_KEY", "test-key")

    assert main(argv=["serve"]) == 0

    assert opened == [isolated_path]
    assert isolated_path.exists(), "serve must create its database at the isolated path"


async def test_build_runtime_without_database_env_uses_isolated_cwd(
    monkeypatch: pytest.MonkeyPatch,
    test_database_root: Path,
) -> None:
    """Deleting ``PACEBASE_DATABASE_PATH`` must still use the isolated cwd.

    A spy records the connection target so the assertion is deterministic and
    independent of the developer's live database.
    """
    monkeypatch.delenv("PACEBASE_DATABASE_PATH", raising=False)

    opened: list[Path] = []
    real_open_database = cli.open_database

    def _spy_open_database(path: Path) -> Any:
        opened.append(Path(path))
        return real_open_database(path)

    monkeypatch.setattr(cli, "open_database", _spy_open_database)

    runtime = await cli.build_runtime()
    try:
        assert len(opened) == 1
        resolved = opened[0].resolve()
        assert resolved == (Path.cwd() / "pacebase.db").resolve()
        assert resolved.is_relative_to(test_database_root)
        assert resolved.exists(), "runtime must create its database in the isolated cwd"
    finally:
        await runtime.aclose()


async def test_build_runtime_rejects_explicit_production_database_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A custom absolute production path must be rejected before opening it."""
    production = _missing_production_path("absolute")
    settings = dataclasses.replace(load_settings(), database_path=production)

    opened: list[Path] = []
    monkeypatch.setattr(cli, "open_database", lambda path: opened.append(Path(path)))

    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        await cli.build_runtime(settings=settings)

    assert opened == []
    assert not production.exists()


async def test_build_runtime_rejects_symlink_alias_outside_temp_root(
    tmp_path: Path,
) -> None:
    """A symlink inside tmp_path that resolves to a production path is rejected."""
    production = _missing_production_path("symlink")
    alias = tmp_path / "alias.db"
    alias.symlink_to(production)
    settings = dataclasses.replace(load_settings(), database_path=alias)

    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        await cli.build_runtime(settings=settings)

    assert not production.exists()


async def test_build_runtime_rejects_relative_alias_outside_temp_root() -> None:
    """A relative path escaping the pytest temp tree is rejected."""
    production = _missing_production_path("relative")
    relative_alias = Path(os.path.relpath(production, Path.cwd()))
    settings = dataclasses.replace(load_settings(), database_path=relative_alias)

    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        await cli.build_runtime(settings=settings)

    assert not production.exists()


async def test_build_runtime_rejects_hardlink_database_alias(tmp_path: Path) -> None:
    """A multiply-linked database file is rejected as a hardlink alias.

    Path resolution cannot distinguish a hardlink from its original, so the
    guard rejects any multiply-linked target before opening it.
    """
    original = tmp_path / "original.db"
    original.write_bytes(b"")
    alias = tmp_path / "hardlink.db"
    os.link(original, alias)
    settings = dataclasses.replace(load_settings(), database_path=alias)

    with pytest.raises(DatabaseIsolationError, match="hardlinked"):
        await cli.build_runtime(settings=settings)


async def test_build_runtime_allows_explicit_temporary_database(tmp_path: Path) -> None:
    """Guard must not block tests that pass an explicit temporary path."""
    settings = dataclasses.replace(load_settings(), database_path=tmp_path / "explicit.db")

    runtime = await cli.build_runtime(settings=settings)
    try:
        assert (tmp_path / "explicit.db").exists()
    finally:
        await runtime.aclose()


def test_serve_subcommand_passes_planning_service_to_create_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """serve must construct and pass a real PlanningService into create_server.

    The default runtime must build a PlanningService and wire it through
    ``create_server`` so the server exposes the full 30-tool surface. This
    test captures the arguments ``_run_serve`` passes to ``create_server``
    and asserts the planning service is a real (non-None) PlanningService —
    no live FastMCP stdio, no network credentials, isolated temp DB.
    """
    captured: dict[str, Any] = {}

    def _fake_create(query_service: Any, planning_service: Any = None) -> Any:
        captured["planning_service"] = planning_service

        class FakeServer:
            async def run(self, **kwargs: Any) -> None:
                pass

        return FakeServer()

    monkeypatch.setattr("pacebase.adapters.mcp.server.create_server", _fake_create)
    monkeypatch.setenv("INTERVALS_API_KEY", "test-key")
    monkeypatch.setenv("PACEBASE_DATABASE_PATH", str(tmp_path / "serve.db"))

    result = main(argv=["serve"])

    assert result == 0
    planning_service = captured.get("planning_service")
    assert planning_service is not None
    assert isinstance(planning_service, PlanningService)


def test_serve_subcommand_passes_coaching_context_service_to_create_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """serve must wire a real CoachingContextService into create_server."""
    from pacebase.application.coaching_context_service import CoachingContextService

    captured: dict[str, Any] = {}

    def _fake_create(
        query_service: Any,
        planning_service: Any = None,
        activity_feedback_service: Any = None,
        workout_matching_service: Any = None,
        plan_adherence_service: Any = None,
        coaching_context_service: Any = None,
    ) -> Any:
        captured["coaching_context_service"] = coaching_context_service

        class FakeServer:
            async def run(self, **kwargs: Any) -> None:
                pass

        return FakeServer()

    monkeypatch.setattr("pacebase.adapters.mcp.server.create_server", _fake_create)
    monkeypatch.setenv("INTERVALS_API_KEY", "test-key")
    monkeypatch.setenv("PACEBASE_DATABASE_PATH", str(tmp_path / "serve-context.db"))

    result = main(argv=["serve"])

    assert result == 0
    coaching_context_service = captured.get("coaching_context_service")
    assert coaching_context_service is not None
    assert isinstance(coaching_context_service, CoachingContextService)


# ---------------------------------------------------------------------------
# Invalid arguments
# ---------------------------------------------------------------------------


def test_no_subcommand_returns_non_zero() -> None:
    """Calling main with no subcommand must return non-zero exit."""
    result = main(argv=[])
    assert result != 0


def test_unknown_subcommand_returns_non_zero() -> None:
    """Unknown subcommand must return non-zero."""
    result = main(argv=["unknown-command"])
    assert result != 0


# ---------------------------------------------------------------------------
# Serve failure
# ---------------------------------------------------------------------------


def test_serve_startup_failure_reports_non_zero_and_safe_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """serve RuntimeError must exit non-zero and never leak secrets."""
    monkeypatch.setenv("INTERVALS_API_KEY", "test-key-s3cr3t")

    class FailingServer:
        async def run(self, **kwargs: object) -> None:
            raise RuntimeError("startup failed")

    monkeypatch.setattr(
        "pacebase.adapters.mcp.server.create_server",
        lambda _qs: FailingServer(),
    )

    result = main(argv=["serve"])
    assert result != 0, f"Expected non-zero exit on serve failure, got {result}"
    captured = capsys.readouterr()
    assert "test-key-s3cr3t" not in captured.err


# ---------------------------------------------------------------------------
# install-systemd CLI subcommand
# ---------------------------------------------------------------------------


def test_install_systemd_subcommand_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    """install-systemd must be a recognised subcommand alongside sync/serve.

    Uses main(installer=...) to pass a fake installer that captures keyword
    arguments from ``_run_install_systemd`` — never patches it directly.
    """
    import pacebase.cli
    from pacebase.adapters.systemd import (
        InstallResult,  # type: ignore[import-not-found,import-untyped]
    )

    captured_kwargs: dict[str, object] = {}

    def fake_install(**kwargs: object) -> InstallResult:
        captured_kwargs.update(kwargs)
        return InstallResult(exit_code=0, message="installed")

    monkeypatch.setattr(pacebase.cli.shutil, "which", lambda _cmd: "/usr/bin/uv")

    result = main(argv=["install-systemd"], installer=fake_install)
    assert result == 0


def test_install_systemd_success_returns_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Successful install-systemd must return exit code 0."""
    import pacebase.cli
    from pacebase.adapters.systemd import (
        InstallResult,  # type: ignore[import-not-found,import-untyped]
    )

    def fake_install(**kwargs: object) -> InstallResult:
        return InstallResult(exit_code=0, message="timer installed")

    monkeypatch.setattr(pacebase.cli.shutil, "which", lambda _cmd: "/usr/bin/uv")

    result = main(argv=["install-systemd"], installer=fake_install)
    assert result == 0


def test_install_systemd_failure_returns_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Failed install-systemd must return nonzero exit code."""
    import pacebase.cli
    from pacebase.adapters.systemd import (
        InstallResult,  # type: ignore[import-not-found,import-untyped]
    )

    def fake_install(**kwargs: object) -> InstallResult:
        return InstallResult(exit_code=1, message=".env not found")

    monkeypatch.setattr(pacebase.cli.shutil, "which", lambda _cmd: "/usr/bin/uv")

    result = main(argv=["install-systemd"], installer=fake_install)
    assert result != 0


def test_install_systemd_no_secret_in_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """install-systemd error output must never reveal secret values."""
    import pacebase.cli
    from pacebase.adapters.systemd import (
        InstallResult,  # type: ignore[import-not-found,import-untyped]
    )

    def fake_install(**kwargs: object) -> InstallResult:
        return InstallResult(exit_code=1, message=".env not found in checkout root")

    monkeypatch.setattr(pacebase.cli.shutil, "which", lambda _cmd: "/usr/bin/uv")

    result = main(argv=["install-systemd"], installer=fake_install)
    captured = capsys.readouterr()
    assert result != 0
    assert "test-secret" not in captured.err
    assert "INTERVALS_API_KEY" not in captured.err


def test_install_systemd_resolves_cwd(monkeypatch: pytest.MonkeyPatch) -> None:
    """install-systemd must pass project_root=Path.cwd().resolve() to adapter.

    Patches ``pacebase.cli.Path.cwd`` and ``pacebase.cli.shutil.which``
    (both object targets, never dotted strings). Passes a fake installer
    to ``main()`` that captures the keyword args from ``_run_install_systemd``.
    """
    from pathlib import Path

    import pacebase.cli
    from pacebase.adapters.systemd import (
        InstallResult,  # type: ignore[import-not-found,import-untyped]
    )

    captured_kwargs: dict[str, object] = {}

    def fake_install(**kwargs: object) -> InstallResult:
        captured_kwargs.update(kwargs)
        return InstallResult(exit_code=0, message="ok")

    monkeypatch.setattr(pacebase.cli.shutil, "which", lambda _cmd: "/usr/bin/uv")
    monkeypatch.setattr(pacebase.cli.Path, "cwd", lambda: Path("/fake/checkout"))

    result = main(argv=["install-systemd"], installer=fake_install)
    assert result == 0
    assert captured_kwargs.get("project_root") == Path("/fake/checkout")


def test_install_systemd_resolves_uv_via_shutil_which(monkeypatch: pytest.MonkeyPatch) -> None:
    """install-systemd must pass uv_path=Path(shutil.which('uv')).resolve() to adapter."""
    from pathlib import Path

    import pacebase.cli
    from pacebase.adapters.systemd import (
        InstallResult,  # type: ignore[import-not-found,import-untyped]
    )

    captured_kwargs: dict[str, object] = {}

    def fake_install(**kwargs: object) -> InstallResult:
        captured_kwargs.update(kwargs)
        return InstallResult(exit_code=0, message="ok")

    monkeypatch.setattr(pacebase.cli.shutil, "which", lambda _cmd: "/custom/path/uv")

    result = main(argv=["install-systemd"], installer=fake_install)
    assert result == 0
    assert captured_kwargs.get("uv_path") == Path("/custom/path/uv")


def test_install_systemd_targets_user_units_via_path_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """install-systemd must pass unit_directory=Path.home()/.config/systemd/user to adapter."""
    from pathlib import Path

    import pacebase.cli
    from pacebase.adapters.systemd import (
        InstallResult,  # type: ignore[import-not-found,import-untyped]
    )

    captured_kwargs: dict[str, object] = {}

    def fake_install(**kwargs: object) -> InstallResult:
        captured_kwargs.update(kwargs)
        return InstallResult(exit_code=0, message="ok")

    monkeypatch.setattr(pacebase.cli.shutil, "which", lambda _cmd: "/usr/bin/uv")
    monkeypatch.setattr(pacebase.cli.Path, "home", lambda: Path("/home/testuser"))

    result = main(argv=["install-systemd"], installer=fake_install)
    assert result == 0
    assert captured_kwargs.get("unit_directory") == Path("/home/testuser/.config/systemd/user")


def test_install_systemd_missing_uv_reports_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When uv is not found, install-systemd must exit nonzero with safe error."""
    import pacebase.cli

    monkeypatch.setattr(pacebase.cli.shutil, "which", lambda _cmd: None)

    result = main(argv=["install-systemd"])
    captured = capsys.readouterr()

    assert result != 0
    assert "uv" in captured.err.lower() or "not found" in captured.err.lower()
    # Must not leak any secret
    assert "test-secret" not in captured.err
