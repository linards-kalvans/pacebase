"""User-level systemd installer adapter.

Renders two owned unit files (``pacebase-sync.service`` and
``pacebase-sync.timer``) and orchestrates ``systemctl --user
daemon-reload`` followed by ``enable --now`` via an injected runner.
No state is held beyond the absolute paths resolved at install time.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

SERVICE_FILENAME = "pacebase-sync.service"
TIMER_FILENAME = "pacebase-sync.timer"
TIMER_NAME = "pacebase-sync.timer"

RunFn = Callable[[list[str]], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class RenderedUnits:
    """Two owned unit files rendered with absolute paths."""

    service: str
    timer: str


@dataclass(frozen=True)
class InstallResult:
    """Outcome of ``install_user_units`` — exit code and safe message."""

    exit_code: int
    message: str


def _quote_systemd(value: str) -> str:
    """Render a unit directive value using systemd double-quote syntax.

    Plain paths with no spaces, tabs, or quotes stay unquoted. Values
    that contain whitespace or quote characters are wrapped in double
    quotes; embedded backslashes and double quotes are escaped per
    systemd's C-style string rules.
    """
    if not any(ch.isspace() or ch in ('"', "\\") for ch in value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_units(*, project_root: Path, uv_path: Path) -> RenderedUnits:
    """Render the two unit file contents with absolute paths.

    The renderer never reads ``project_root / .env`` or any environment
    value. Path directives use systemd's double-quote syntax only when
    the path contains whitespace or quote characters; otherwise they
    appear unquoted.
    """
    q_root = _quote_systemd(str(project_root))
    q_env = _quote_systemd(str(project_root / ".env"))
    q_uv = _quote_systemd(str(uv_path))

    service = (
        "[Unit]\n"
        "Description=Pacebase fitness data sync\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={q_root}\n"
        f"EnvironmentFile={q_env}\n"
        f"ExecStart={q_uv} run pacebase sync\n"
    )
    timer = (
        "[Unit]\n"
        "Description=Pacebase 30-minute sync timer\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=5min\n"
        "OnCalendar=*:07,37\n"
        "AccuracySec=1m\n"
        "Persistent=true\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return RenderedUnits(service=service, timer=timer)


def install_user_units(
    *,
    project_root: Path,
    unit_directory: Path,
    uv_path: Path,
    run: RunFn,
) -> InstallResult:
    """Write unit files and trigger user systemd reload + enable.

    Preconditions (checked before any directory creation or subprocess
    invocation): ``project_root`` must exist, the checkout's ``.env``
    must exist, and ``uv_path`` must be a file. Returns an
    ``InstallResult`` with a safe, redacted message on any failure.
    """
    if not project_root.is_dir():
        return InstallResult(exit_code=1, message="Cannot determine checkout root.")
    if not (project_root / ".env").is_file():
        return InstallResult(exit_code=1, message=".env not found in checkout root.")
    if not uv_path.is_file():
        return InstallResult(exit_code=1, message="uv not found on PATH.")

    units = render_units(project_root=project_root, uv_path=uv_path)

    try:
        unit_directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return InstallResult(
            exit_code=1,
            message=f"Cannot write unit files: {exc}",
        )

    (unit_directory / SERVICE_FILENAME).write_text(units.service, encoding="utf-8")
    (unit_directory / TIMER_FILENAME).write_text(units.timer, encoding="utf-8")

    reload = run(["systemctl", "--user", "daemon-reload"])
    if reload.returncode != 0:
        return InstallResult(
            exit_code=1,
            message="systemctl daemon-reload failed.",
        )

    enable = run(["systemctl", "--user", "enable", "--now", TIMER_NAME])
    if enable.returncode != 0:
        return InstallResult(
            exit_code=1,
            message="systemctl enable --now failed.",
        )

    return InstallResult(
        exit_code=0,
        message=(f"Installed {SERVICE_FILENAME} and {TIMER_FILENAME}; timer enabled and started."),
    )
