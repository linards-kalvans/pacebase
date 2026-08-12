# Systemd User Scheduler Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Install and enable a user-level systemd timer that invokes `pacebase sync` every 30 minutes from current checkout.

**Architecture:** Keep scheduling outside Pacebase sync domain. Add a CLI-only installer that resolves current checkout and `uv`, renders two unit files with absolute paths, then controls user systemd via a thin subprocess adapter. No scheduler state, timer logic, or systemd import enters domain, application, analytics, or sync services.

**Tech Stack:** Python 3.14+, standard library `pathlib`, `shutil`, `subprocess`, `argparse`; pytest, ruff, mypy.

---

## File map

| File | Change |
|---|---|
| `src/pacebase/adapters/systemd.py` | Render owned user-unit contents; write files; call `systemctl --user` through injected runner. |
| `src/pacebase/cli.py` | Register `install-systemd`; validate command inputs; return installer exit status. |
| `tests/unit/test_systemd.py` | Offline render, precondition, write, command-order, failure, and overwrite tests. |
| `tests/integration/test_cli.py` | CLI success/failure contracts using injected installer. |
| `README.md` | Replace generic systemd reference with install, status, and journal commands. |

## Acceptance criteria

1. `pacebase install-systemd` creates only `pacebase-sync.service` and `pacebase-sync.timer` in `~/.config/systemd/user`.
2. Units contain absolute checkout path, absolute `uv` executable, checkout `.env`, `Type=oneshot`, and `uv run pacebase sync`.
3. Timer contains `OnUnitActiveSec=30m`, `AccuracySec=1m`, `WantedBy=timers.target`, and no `Persistent=` setting.
4. Installer refuses missing checkout, `.env`, `uv`, or user config directory error before systemctl execution; errors disclose neither environment content nor API key.
5. Successful command order: `daemon-reload`, then `enable --now pacebase-sync.timer`.
6. Systemctl failure returns non-zero; timer enable is not attempted after daemon-reload failure.
7. All unit tests use injected filesystem/subprocess boundaries; no user systemd daemon runs during tests.

## Tasks

### Task 1: Add red unit tests for renderer and installer

**Files:**
- Create: `tests/unit/test_systemd.py`

- [ ] **Step 1: Write focused failing tests**

```python
def test_rendered_timer_is_non_persistent_and_runs_every_30_minutes() -> None:
    units = render_units(project_root=Path("/srv/pacebase"), uv_path=Path("/usr/bin/uv"))
    assert "OnUnitActiveSec=30m" in units.timer
    assert "AccuracySec=1m" in units.timer
    assert "Persistent=" not in units.timer


def test_install_writes_units_then_reloads_and_enables(tmp_path: Path) -> None:
    commands: list[list[str]] = []
    result = install_user_units(
        project_root=project, unit_directory=unit_dir, uv_path=uv, run=commands.append
    )
    assert result.exit_code == 0
    assert commands == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "pacebase-sync.timer"],
    ]
```

Cover missing `.env`, missing `uv`, overwrite of both owned files, daemon-reload failure preventing enable, enable failure after reload, and error redaction. Use a runner fake that returns `subprocess.CompletedProcess` values; never invoke real `systemctl`.

- [ ] **Step 2: Verify red phase**

Run: `uv run pytest tests/unit/test_systemd.py -q`  
Expected: FAIL at collection because `pacebase.adapters.systemd` does not exist.

### Task 2: Implement isolated systemd adapter

**Files:**
- Create: `src/pacebase/adapters/systemd.py`

- [ ] **Step 1: Define narrow public API**

```python
@dataclass(frozen=True)
class RenderedUnits:
    service: str
    timer: str


@dataclass(frozen=True)
class InstallResult:
    exit_code: int
    message: str


def render_units(*, project_root: Path, uv_path: Path) -> RenderedUnits:
    raise NotImplementedError


def install_user_units(
    *,
    project_root: Path,
    unit_directory: Path,
    uv_path: Path,
    run: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> InstallResult:
    raise NotImplementedError
```

- [ ] **Step 2: Implement only approved service/timer**

Render exactly these relevant fields, quoting/escaping paths using systemd-safe unit values:

```ini
[Service]
Type=oneshot
WorkingDirectory=/absolute/checkout
EnvironmentFile=/absolute/checkout/.env
ExecStart=/absolute/uv run pacebase sync
```

```ini
[Timer]
OnUnitActiveSec=30m
AccuracySec=1m

[Install]
WantedBy=timers.target
```

Validate `project_root.is_dir()`, `(project_root / ".env").is_file()`, and `uv_path.is_file()` before creating `unit_directory`. Write only `pacebase-sync.service` and `pacebase-sync.timer`, using UTF-8 and a final newline. Call runner with `systemctl --user daemon-reload`; only after zero return code call `systemctl --user enable --now pacebase-sync.timer`. Return safe generic messages; never read, log, or include `.env` content.

- [ ] **Step 3: Verify adapter**

Run: `uv run pytest tests/unit/test_systemd.py -q`  
Expected: PASS.

### Task 3: Expose install CLI and document operation

**Files:**
- Modify: `src/pacebase/cli.py`
- Modify: `tests/integration/test_cli.py`
- Modify: `README.md`

- [ ] **Step 1: Write failing CLI tests**

```python
def test_install_systemd_returns_zero_after_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pacebase.cli.install_user_units", lambda **_: InstallResult(0, "installed")
    )
    assert main(["install-systemd"]) == 0


def test_install_systemd_returns_failure_without_secret_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["install-systemd"], installer=missing_env_installer) == 1
    assert "test-secret" not in capsys.readouterr().err
```

Also assert CLI registers `install-systemd` with existing `sync` and `serve`, uses current checkout root (`Path.cwd().resolve()`), resolves `uv` through `shutil.which`, and prints only safe installer outcome to stderr.

- [ ] **Step 2: Verify CLI red phase**

Run: `uv run pytest tests/integration/test_cli.py -k install_systemd -q`  
Expected: FAIL because command is absent.

- [ ] **Step 3: Add command without changing sync/serve behavior**

Add parser subcommand `install-systemd`. Implement `_run_install_systemd()` to resolve `Path.cwd().resolve()`, use `shutil.which("uv")`, target `Path.home() / ".config/systemd/user"`, and call adapter. Missing uv returns exit `1` with `pacebase install-systemd: uv executable not found` on stderr. Print successful safe result to stderr; do not print unit contents or environment values. Keep `sync` and `serve` code paths unchanged.

- [ ] **Step 4: Document operation**

Replace README generic systemd line with:

```bash
uv run pacebase install-systemd
systemctl --user status pacebase-sync.timer
journalctl --user -u pacebase-sync.service
```

State current checkout and `.env` must remain at same absolute path after installation; rerun installer after moving checkout. State no missed-run catch-up occurs.

- [ ] **Step 5: Verify full change**

Run: `uv run pytest -q -W error && uv run ruff format --check . && uv run ruff check . && uv run mypy src && git diff --check`  
Expected: all pass.

## Plan self-review

- Requirements 1–6 map to Tasks 1–3.
- No system service, root command, catch-up, uninstall, multiple schedule, or internal scheduler added.
- Adapter API names used in tests and CLI are defined in Task 2.
- Tests run offline and cannot invoke a real systemd daemon.
