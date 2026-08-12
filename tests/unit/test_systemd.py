"""Unit tests for pacebase.adapters.systemd — render and installer (RED phase).

Tests cover:
- Service unit content (Type, WorkingDirectory, EnvironmentFile, ExecStart)
- Timer unit content (OnUnitActiveSec, AccuracySec, WantedBy, no Persistent)
- File write: only pacebase-sync.service/.timer written, overwrite idempotent,
  unrelated pre-existing user units preserved
- Command order: daemon-reload before enable --now; reload failure blocks enable
- Precondition failures: missing .env, missing project root, missing uv
- Failure modes: daemon-reload fails, enable fails, files remain on disk
- Secret safety: no .env content in error messages

All installer tests use temp paths meeting precondition checks.
All runners return subprocess.CompletedProcess (not None).
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path


def _import_systemd():
    """Import the systemd adapter. Raises ModuleNotFoundError until implemented."""
    from pacebase.adapters.systemd import (  # type: ignore[import-not-found,import-untyped]
        InstallResult,
        RenderedUnits,
        install_user_units,
        render_units,
    )

    return render_units, install_user_units, RenderedUnits, InstallResult


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _capture_ok(
    commands: list[list[str]],
) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
    """Return a runner that appends each command to *commands* and returns success."""

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    return runner


def _failing_runner(
    commands: list[list[str]], returncode: int = 1
) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
    """Return a runner that appends each command and returns failure."""

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        return subprocess.CompletedProcess(
            args=cmd, returncode=returncode, stdout="", stderr="fail"
        )

    return runner


def _make_uv_path(under: Path) -> Path:
    """Create a real uv executable file under the temp directory."""
    path = under / "uv"
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def _make_project(under: Path, name: str = "pacebase") -> Path:
    """Create a minimal valid project dir with .env."""
    root = under / name
    root.mkdir()
    (root / ".env").write_text("INTERVALS_API_KEY=test-key-12345")
    return root


def _make_unit_dir(under: Path, name: str = "systemd-user") -> Path:
    """Create a user systemd unit directory."""
    d = under / name
    d.mkdir()
    return d


# ---------------------------------------------------------------------------
# Render tests
# ---------------------------------------------------------------------------


def test_rendered_service_has_correct_fields(tmp_path: Path) -> None:
    """Rendered service must contain Type=oneshot and absolute paths."""
    render_units, _install, _RenderedUnits, _InstallResult = _import_systemd()

    project = Path("/srv/pacebase")
    uv = _make_uv_path(tmp_path)

    units = render_units(project_root=project, uv_path=uv)

    assert "[Service]" in units.service
    assert "Type=oneshot" in units.service
    assert "WorkingDirectory=/srv/pacebase" in units.service
    assert "EnvironmentFile=/srv/pacebase/.env" in units.service
    assert str(uv) in units.service
    assert "run pacebase sync" in units.service


def test_rendered_service_uses_absolute_paths_only(tmp_path: Path) -> None:
    """Service unit must never contain a relative path."""
    render_units, _install, _RenderedUnits, _InstallResult = _import_systemd()

    project = Path("/opt/pacebase-checkout")
    uv = _make_uv_path(tmp_path)

    units = render_units(project_root=project, uv_path=uv)

    assert "WorkingDirectory=/opt/pacebase-checkout" in units.service
    assert "EnvironmentFile=/opt/pacebase-checkout/.env" in units.service
    assert str(uv) in units.service
    assert "run pacebase sync" in units.service
    assert "WorkingDirectory=." not in units.service
    assert "WorkingDirectory=.." not in units.service


def test_rendered_timer_has_correct_fields(tmp_path: Path) -> None:
    """Timer must contain OnUnitActiveSec=30m, AccuracySec=1m, WantedBy, no Persistent."""
    render_units, _install, _RenderedUnits, _InstallResult = _import_systemd()

    uv = _make_uv_path(tmp_path)
    units = render_units(project_root=Path("/srv/pacebase"), uv_path=uv)

    assert "OnUnitActiveSec=30m" in units.timer
    assert "AccuracySec=1m" in units.timer
    assert "[Install]" in units.timer
    assert "WantedBy=timers.target" in units.timer
    assert "Persistent" not in units.timer


def test_rendered_timer_excludes_persistent_explicitly(tmp_path: Path) -> None:
    """Timer must not contain Persistent= at all, not even Persistent=false."""
    render_units, _install, _RenderedUnits, _InstallResult = _import_systemd()

    uv = _make_uv_path(tmp_path)
    units = render_units(project_root=Path("/srv/pacebase"), uv_path=uv)

    for line in units.timer.splitlines():
        assert "Persistent" not in line, f"Unexpected Persistent in line: {line!r}"


def test_rendered_service_description_is_present(tmp_path: Path) -> None:
    """Service unit must include the required Description."""
    render_units, _install, _RenderedUnits, _InstallResult = _import_systemd()

    uv = _make_uv_path(tmp_path)
    units = render_units(project_root=Path("/srv/pacebase"), uv_path=uv)

    assert "Description=Pacebase fitness data sync" in units.service


def test_rendered_timer_description_is_present(tmp_path: Path) -> None:
    """Timer unit must include the required Description."""
    render_units, _install, _RenderedUnits, _InstallResult = _import_systemd()

    uv = _make_uv_path(tmp_path)
    units = render_units(project_root=Path("/srv/pacebase"), uv_path=uv)

    assert "Description=Pacebase 30-minute sync timer" in units.timer


def test_rendered_units_is_not_empty(tmp_path: Path) -> None:
    """Both service and timer strings must be non-empty."""
    render_units, _install, _RenderedUnits, _InstallResult = _import_systemd()

    uv = _make_uv_path(tmp_path)
    units = render_units(project_root=Path("/srv/pacebase"), uv_path=uv)

    assert len(units.service) > 0
    assert len(units.timer) > 0
    assert isinstance(units.service, str)
    assert isinstance(units.timer, str)


# ---------------------------------------------------------------------------
# Render — space-safe quoting (systemd double-quote syntax)
# ---------------------------------------------------------------------------


def test_rendered_service_quotes_project_path_with_spaces(tmp_path: Path) -> None:
    """Project root containing spaces must be double-quoted in WorkingDirectory
    and EnvironmentFile using systemd inline quoting syntax."""
    render_units, _install, _RenderedUnits, _InstallResult = _import_systemd()

    project = Path("/srv/Pace Base")
    uv = _make_uv_path(tmp_path)

    units = render_units(project_root=project, uv_path=uv)

    assert 'WorkingDirectory="/srv/Pace Base"' in units.service
    assert 'EnvironmentFile="/srv/Pace Base/.env"' in units.service


def test_rendered_service_quotes_uv_path_with_spaces(tmp_path: Path) -> None:
    """uv executable path containing spaces must be double-quoted in ExecStart
    using systemd inline quoting syntax."""
    render_units, _install, _RenderedUnits, _InstallResult = _import_systemd()

    project = Path("/srv/pacebase")
    uv = Path("/home/user/.local/bin/uv tool")

    units = render_units(project_root=project, uv_path=uv)

    assert 'ExecStart="/home/user/.local/bin/uv tool" run pacebase sync' in units.service


def test_rendered_service_quotes_both_project_and_uv_with_spaces(tmp_path: Path) -> None:
    """When both project root and uv path contain spaces, all three path fields
    must be double-quoted independently."""
    render_units, _install, _RenderedUnits, _InstallResult = _import_systemd()

    project = Path("/srv/Pace Base")
    uv = Path("/opt/uv runner")

    units = render_units(project_root=project, uv_path=uv)

    assert 'WorkingDirectory="/srv/Pace Base"' in units.service
    assert 'EnvironmentFile="/srv/Pace Base/.env"' in units.service
    assert 'ExecStart="/opt/uv runner" run pacebase sync' in units.service


def test_rendered_service_no_quotes_for_path_without_spaces(tmp_path: Path) -> None:
    """Paths without spaces must not be wrapped in double quotes."""
    render_units, _install, _RenderedUnits, _InstallResult = _import_systemd()

    project = Path("/srv/pacebase")
    uv = _make_uv_path(tmp_path)

    units = render_units(project_root=project, uv_path=uv)

    assert "WorkingDirectory=/srv/pacebase" in units.service
    assert 'WorkingDirectory="' not in units.service
    assert "EnvironmentFile=/srv/pacebase/.env" in units.service
    assert 'EnvironmentFile="' not in units.service
    assert f"ExecStart={uv}" in units.service
    assert 'ExecStart="' not in units.service


# ---------------------------------------------------------------------------
# Installer — writes only owned files, preserves pre-existing user units
# ---------------------------------------------------------------------------


def test_install_writes_owned_files_and_preserves_others(tmp_path: Path) -> None:
    """install_user_units writes pacebase-* units and leaves unrelated files alone."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    unit_dir = _make_unit_dir(tmp_path)
    # Pre-existing unrelated user unit
    (unit_dir / "other-user.service").write_text("[Service]\n")
    uv = _make_uv_path(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=uv,
        run=_capture_ok(commands),
    )

    assert result.exit_code == 0

    files = sorted(f.name for f in unit_dir.iterdir() if f.is_file())
    assert "pacebase-sync.service" in files
    assert "pacebase-sync.timer" in files
    assert "other-user.service" in files  # preserved
    assert len(files) == 3  # two owned + one pre-existing, no extras


def test_install_only_writes_owned_files(tmp_path: Path) -> None:
    """install_user_units must never create files beyond the two owned units."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    unit_dir = _make_unit_dir(tmp_path)
    # Pre-existing random file
    (unit_dir / "some-other.service").write_text("[Service]\n")
    uv = _make_uv_path(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=uv,
        run=_capture_ok(commands),
    )

    assert result.exit_code == 0
    files = sorted(f.name for f in unit_dir.iterdir() if f.is_file())
    assert "pacebase-sync.service" in files
    assert "pacebase-sync.timer" in files
    assert "some-other.service" in files
    assert len(files) == 3


# ---------------------------------------------------------------------------
# Installer — command order
# ---------------------------------------------------------------------------


def test_install_exact_command_order(tmp_path: Path) -> None:
    """daemon-reload first, then enable --now. Uses valid temp project dir."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    unit_dir = _make_unit_dir(tmp_path)
    uv = _make_uv_path(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=uv,
        run=_capture_ok(commands),
    )

    assert result.exit_code == 0
    assert len(commands) == 2
    assert commands[0] == ["systemctl", "--user", "daemon-reload"]
    assert commands[1] == ["systemctl", "--user", "enable", "--now", "pacebase-sync.timer"]


# ---------------------------------------------------------------------------
# Installer — overwrite / idempotency
# ---------------------------------------------------------------------------


def test_install_overwrites_existing_files(tmp_path: Path) -> None:
    """Installing twice overwrites same two files; no extra files; pre-existing preserved."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    unit_dir = _make_unit_dir(tmp_path)
    (unit_dir / "extra-user.timer").write_text("[Timer]\n")
    uv = _make_uv_path(tmp_path)

    commands: list[list[str]] = []

    # First install
    result1 = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=uv,
        run=_capture_ok(commands),
    )
    assert result1.exit_code == 0
    first_files = sorted(f.name for f in unit_dir.iterdir() if f.is_file())

    # Second install — same files, no duplicates, pre-existing preserved
    result2 = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=uv,
        run=_capture_ok(commands),
    )
    assert result2.exit_code == 0

    second_files = sorted(f.name for f in unit_dir.iterdir() if f.is_file())
    assert second_files == first_files
    assert "pacebase-sync.service" in second_files
    assert "pacebase-sync.timer" in second_files
    assert "extra-user.timer" in second_files
    assert len(second_files) == 3


# ---------------------------------------------------------------------------
# Precondition failures
# ---------------------------------------------------------------------------


def test_install_missing_env_fails(tmp_path: Path) -> None:
    """install_user_units fails when .env is missing in project root."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = tmp_path / "no-env"
    project.mkdir()  # dir exists, .env does not
    unit_dir = _make_unit_dir(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=_make_uv_path(tmp_path),
        run=_capture_ok(commands),
    )

    assert result.exit_code != 0
    assert commands == []  # No systemctl calls made


def test_install_missing_project_root_fails(tmp_path: Path) -> None:
    """install_user_units fails when project root is not a directory."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    bad_root = tmp_path / "does-not-exist"
    unit_dir = _make_unit_dir(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=bad_root,
        unit_directory=unit_dir,
        uv_path=_make_uv_path(tmp_path),
        run=_capture_ok(commands),
    )

    assert result.exit_code != 0
    assert commands == []


def test_install_missing_uv_fails(tmp_path: Path) -> None:
    """install_user_units fails when uv path is not a file."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    unit_dir = _make_unit_dir(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=Path("/nonexistent/uv"),
        run=_capture_ok(commands),
    )

    assert result.exit_code != 0
    assert commands == []


def test_install_creates_unit_directory_if_missing(tmp_path: Path) -> None:
    """install_user_units creates the unit directory if it does not exist."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    unit_dir = tmp_path / "new-systemd-user"  # does not exist yet
    uv = _make_uv_path(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=uv,
        run=_capture_ok(commands),
    )

    assert result.exit_code == 0
    assert unit_dir.is_dir()


# ---------------------------------------------------------------------------
# systemctl failure after files written
# ---------------------------------------------------------------------------


def test_install_daemon_reload_failure_blocks_enable(tmp_path: Path) -> None:
    """daemon-reload failure returns nonzero and does NOT call enable --now."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    unit_dir = _make_unit_dir(tmp_path)
    uv = _make_uv_path(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=uv,
        run=_failing_runner(commands, returncode=1),
    )

    assert result.exit_code != 0
    assert commands == [["systemctl", "--user", "daemon-reload"]]
    assert len(commands) == 1  # enable --now must NOT be called


def test_install_daemon_reload_failure_files_still_written(tmp_path: Path) -> None:
    """When daemon-reload fails, unit files remain on disk (idempotent)."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    unit_dir = _make_unit_dir(tmp_path)
    uv = _make_uv_path(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=uv,
        run=_failing_runner(commands, returncode=1),
    )

    assert result.exit_code != 0
    assert (unit_dir / "pacebase-sync.service").exists()
    assert (unit_dir / "pacebase-sync.timer").exists()


def test_install_enable_failure_returns_nonzero(tmp_path: Path) -> None:
    """enable --now failure returns nonzero; files remain on disk."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    unit_dir = _make_unit_dir(tmp_path)
    uv = _make_uv_path(tmp_path)

    commands: list[list[str]] = []
    call_count = [0]

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        call_count[0] += 1
        if call_count[0] == 1:
            # daemon-reload succeeds
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        # enable --now fails
        return subprocess.CompletedProcess(args=cmd, returncode=5, stdout="", stderr="fail")

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=uv,
        run=runner,
    )

    assert result.exit_code != 0
    assert len(commands) == 2
    assert commands[0] == ["systemctl", "--user", "daemon-reload"]
    assert commands[1] == ["systemctl", "--user", "enable", "--now", "pacebase-sync.timer"]
    assert (unit_dir / "pacebase-sync.service").exists()
    assert (unit_dir / "pacebase-sync.timer").exists()


# ---------------------------------------------------------------------------
# Secret safety
# ---------------------------------------------------------------------------


def test_no_secret_in_success_message(tmp_path: Path) -> None:
    """Success message must never contain .env content."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    (project / ".env").write_text("INTERVALS_API_KEY=super-secret-key-abc123")
    unit_dir = _make_unit_dir(tmp_path)
    uv = _make_uv_path(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=uv,
        run=_capture_ok(commands),
    )

    assert result.exit_code == 0
    assert "super-secret-key-abc123" not in result.message
    assert "INTERVALS_API_KEY" not in result.message


def test_no_secret_in_error_message(tmp_path: Path) -> None:
    """Error messages must never contain .env content."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    (project / ".env").write_text("INTERVALS_API_KEY=another-secret-xyz")
    unit_dir = _make_unit_dir(tmp_path)
    uv = _make_uv_path(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=uv,
        run=_failing_runner(commands, returncode=1),
    )

    assert result.exit_code != 0
    assert "another-secret-xyz" not in result.message
    assert "INTERVALS_API_KEY" not in result.message


def test_no_secret_in_missing_env_error(tmp_path: Path) -> None:
    """Missing .env error must only say .env is missing, never read file content."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = tmp_path / "pacebase"
    project.mkdir()
    # .env does NOT exist
    unit_dir = _make_unit_dir(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=_make_uv_path(tmp_path),
        run=_capture_ok(commands),
    )

    assert result.exit_code != 0
    assert ".env" in result.message.lower()


def test_no_secret_in_message_even_with_dotenv_present(tmp_path: Path) -> None:
    """Even with a populated .env, precondition error must not echo secret."""
    _render, install_user_units, _RenderedUnits, _InstallResult = _import_systemd()

    project = _make_project(tmp_path)
    (project / ".env").write_text("SECRET_TOKEN=do-not-leak-this\nOTHER=bar")
    unit_dir = _make_unit_dir(tmp_path)

    commands: list[list[str]] = []

    result = install_user_units(
        project_root=project,
        unit_directory=unit_dir,
        uv_path=_make_uv_path(tmp_path),
        run=_failing_runner(commands, returncode=1),
    )

    assert "do-not-leak-this" not in result.message
