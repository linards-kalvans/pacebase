# Pacebase — User-Systemd Scheduler Design Specification

**Date:** 2026-08-11
**Status:** Approved
**Scope:** Implementation-ready specification for the systemd user-timer installer.

---

## 1. Goal

Provide a one-command installation (`pacebase install-systemd`) that configures a user-level systemd timer to invoke `pacebase sync` every 30 minutes. The installer writes exactly two unit files under `~/.config/systemd/user/`, enables the timer, and fails loudly on any precondition violation. No root, no sudo, no system-wide service.

---

## 2. Requirements

| # | Requirement |
|---|-------------|
| 1 | **CLI command:** `pacebase install-systemd` — new subcommand alongside existing `sync`. |
| 2 | **User systemd only:** Unit files written to `~/.config/systemd/user/pacebase-sync.service` and `~/.config/systemd/user/pacebase-sync.timer`. No system-level units. |
| 3 | **Schedule:** Every 30 minutes. Timer uses `OnUnitActiveSec=30m`, `AccuracySec=1m`. No `Persistent=true`; missed intervals do not catch up. |
| 4 | **Preconditions:** Checkout root directory must exist; `.env` file must exist in checkout root. Installer resolves both paths at install time. |
| 5 | **Service definition:** `Type=oneshot`, `WorkingDirectory` set to absolute checkout path, `EnvironmentFile` pointing to absolute `.env` path, `ExecStart` using absolute `uv` path plus `run pacebase sync`. |
| 6 | **Installer behavior:** Renders both unit files with resolved absolute paths. Overwrites only its two owned unit files. Runs `systemctl --user daemon-reload`, then `systemctl --user enable --now pacebase-sync.timer`. |
| 7 | **Failure behavior:** Any missing precondition or `systemctl` failure returns nonzero exit code. Secrets are never revealed; `.env` content is never printed. |
| 8 | **No scheduler logic in core sync:** Pacebase's `sync` command knows nothing about systemd, timers, or scheduling. It simply performs ingestion when invoked. |

---

## 3. Flow Diagram

```
┌──────────────────────────────────────────────────────────────┐
│                  pacebase install-systemd                     │
│                                                              │
│  1. Resolve checkout root (parent of pyproject.toml or       │
│     CWD if pyproject.toml absent).                           │
│                                                              │
│  2. Resolve absolute uv executable (shutil.which("uv")).     │
│                                                              │
│  3. Validate preconditions:                                  │
│     a. Checkout root exists.                                 │
│     b. .env exists in checkout root.                         │
│     c. uv executable found.                                  │
│     → Any fail: error + nonzero exit.                        │
│                                                              │
│  4. Render pacebase-sync.service:                            │
│     [Unit]                                                   │
│     Description=Pacebase fitness data sync                   │
│                                                              │
│     [Service]                                                │
│     Type=oneshot                                             │
│     WorkingDirectory=<absolute_checkout_root>                │
│     EnvironmentFile=<absolute_env_path>                      │
│     ExecStart=<absolute_uv_path> run pacebase sync           │
│                                                              │
│  5. Render pacebase-sync.timer:                              │
│     [Unit]                                                   │
│     Description=Pacebase 30-minute sync timer                │
│                                                              │
│     [Timer]                                                  │
│     OnUnitActiveSec=30m                                      │
│     AccuracySec=1m                                           │
│     Persistent=false (implicit; do not set)                  │
│                                                              │
│  6. Write both unit files to ~/.config/systemd/user/         │
│     (overwrite only these two).                              │
│                                                              │
│  7. Run: systemctl --user daemon-reload                      │
│     → On failure: error + nonzero exit.                      │
│                                                              │
│  8. Run: systemctl --user enable --now pacebase-sync.timer   │
│     → On failure: error + nonzero exit.                      │
│                                                              │
│  9. Success: print confirmation.                             │
└──────────────────────────────────────────────────────────────┘
```

---

## 4. Service and Timer Unit Contents

### 4.1 `pacebase-sync.service`

```ini
[Unit]
Description=Pacebase fitness data sync

[Service]
Type=oneshot
WorkingDirectory=/absolute/path/to/checkout/root
EnvironmentFile=/absolute/path/to/checkout/root/.env
ExecStart=/absolute/path/to/uv run pacebase sync
```

**Field rationale:**

| Field | Value | Reason |
|-------|-------|--------|
| `Type` | `oneshot` | Sync is a finite command, not a long-running daemon. |
| `WorkingDirectory` | Absolute checkout root | Ensures relative paths (e.g. SQLite DB, `.env` resolution) resolve correctly regardless of caller CWD. |
| `EnvironmentFile` | Absolute `.env` path | Loads `INTERVALS_API_KEY` and other env vars without exposing content in logs. |
| `ExecStart` | Absolute `uv` + `run pacebase sync` | Bypasses `$PATH` lookup; guarantees the checkout's `uv`-managed environment is used. |

### 4.2 `pacebase-sync.timer`

```ini
[Unit]
Description=Pacebase 30-minute sync timer

[Timer]
OnUnitActiveSec=30m
AccuracySec=1m

[Install]
WantedBy=timers.target
```

**Field rationale:**

| Field | Value | Reason |
|-------|-------|--------|
| `OnUnitActiveSec` | `30m` | 30-minute interval between successive sync invocations. |
| `AccuracySec` | `1m` | Allow systemd to batch this timer with others for power savings; jitter of up to 1 minute is acceptable for a sync timer. |
| `Persistent` | (not set) | Explicitly omit. Missed syncs (machine off, user session inactive) do not trigger a catch-up. This is intentional — stale data is preferred over duplicate ingestion from a burst of backlogged syncs. |
| `WantedBy` | `timers.target` | Standard user-timer placement. |

---

## 5. Failure Behavior

| Failure mode | Behavior |
|-------------|----------|
| Checkout root cannot be resolved | Exit nonzero; message: "Cannot determine checkout root." |
| `.env` file missing in checkout root | Exit nonzero; message: ".env not found in checkout root." |
| `uv` executable not found on `$PATH` | Exit nonzero; message: "uv not found on PATH." |
| Unit file write fails (permissions, nonexistent directory) | Exit nonzero; message: "Cannot write unit files: <os error>." |
| `systemctl --user daemon-reload` fails | Exit nonzero; message: "systemctl daemon-reload failed." |
| `systemctl --user enable --now pacebase-sync.timer` fails | Exit nonzero; message: "systemctl enable --now failed." |
| Any `systemctl` failure after unit files are written | Unit files remain on disk (idempotent overwrite). User can retry. |

**Secret safety:** `.env` content is never printed, logged, or echoed. Error messages reference only the operation that failed, never the value of any environment variable.

---

## 6. Test Strategy

### 6.1 Unit Tests (offline, no real systemctl)

| Test | What it asserts |
|------|-----------------|
| `test_uv_resolution_found` | `shutil.which("uv")` returns a path when mocked. |
| `test_uv_resolution_missing` | Returns `None` when mocked; installer exits nonzero. |
| `test_checkout_root_resolved` | Resolves absolute path from `pyproject.toml` parent or CWD. |
| `test_env_missing` | Fails with nonzero exit when `.env` absent. |
| `test_unit_content_rendered` | Rendered `pacebase-sync.service` contains absolute `WorkingDirectory`, `EnvironmentFile`, and `ExecStart` paths. |
| `test_timer_content_rendered` | Rendered `pacebase-sync.timer` contains `OnUnitActiveSec=30m`, `AccuracySec=1m`, and no `Persistent=` line. |
| `test_no_secret_exposure` | No `.env` content appears in any captured output or error message. |

Mocks used: `shutil.which`, `pathlib.Path`, `subprocess.run`, filesystem operations.

### 6.2 CLI Contract Tests

| Test | What it asserts |
|------|-----------------|
| `test_install_success` | Mocked filesystem + subprocess: unit files written, `daemon-reload` called, `enable --now` called, exit code 0. |
| `test_install_env_missing` | Exit nonzero, no files written. |
| `test_install_daemon_reload_failure` | Exit nonzero, files still written (idempotent). |
| `test_install_enable_failure` | Exit nonzero, timer unit file exists on disk. |
| `test_install_overwrites_existing` | Running twice overwrites the same two files; no extra files created. |

---

## 7. Scope Boundary

### In scope

- `pacebase install-systemd` CLI command.
- User systemd unit file generation and placement.
- Timer configuration (30m interval, no catch-up).
- Precondition validation and error reporting.
- `systemctl --user daemon-reload` and `systemctl --user enable --now` invocation.
- Offline unit and CLI contract tests.

### Out of scope

| Item | Reason |
|------|--------|
| System-level service (`/etc/systemd/system/`) | Requires root; MVP targets single-user desktop Linux. |
| Sudo / root installation | Out of scope for personal-fitness MVP. |
| `Persistent=true` / catch-up sync | Missed intervals are intentionally not retried. |
| Multiple schedules (e.g. separate activity vs wellness timers) | Single timer suffices; both datasets are fetched per sync. |
| `uninstall-systemd` command | Manual removal of unit files is acceptable at MVP; can be added later. |
| Scheduler logic inside `pacebase sync` | Sync is a dumb invocation target. Timing, retries, and scheduling are systemd's responsibility. |
| Health checks, watchdog, or restart policies | Not needed for a fire-and-forget sync command. |

---

## 8. Why External Scheduler Owns Timing

Pacebase's `sync` command is an **ingestion primitive**: it fetches data from the provider, normalizes it, upserts into SQLite, and advances the sync cursor. It is deterministic, idempotent, and side-effect-free with respect to scheduling.

The systemd timer is an **external concern** that owns:

| Concern | Owned by |
|---------|----------|
| When to invoke sync | systemd timer (`OnUnitActiveSec`) |
| Interval jitter / batching | systemd (`AccuracySec`) |
| Missed-run policy | systemd (`Persistent` absent) |
| Service lifecycle (enable/disable) | systemd (`systemctl enable --now`) |
| Ingestion logic, cursor management, idempotency | Pacebase `sync` command |
| Provider API interaction, normalization, upsert | Pacebase `sync` command |

This separation means the sync command can be invoked manually (`pacebase sync`), by a cron job, by another agent, or by systemd — and behaves identically in all cases. The scheduler is a deployment detail, not a domain concern.

---

*End of specification.*
