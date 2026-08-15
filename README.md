# Pacebase

Vendor-neutral personal fitness ingestion and data-serving platform.

```text
Intervals.icu → raw payloads + normalized SQLite → deterministic analytics → MCP stdio
```

Pacebase pulls training and wellness data from Intervals.icu, persists
immutable raw payloads with provenance, normalizes them into indexed
SQLite tables, computes deterministic recovery and volume analytics at
read time, and serves eight read-only tools over the local FastMCP
stdio transport.

## Install

Pacebase targets Python 3.14+ on Linux. The recommended workflow uses
`uv`:

```bash
uv sync
```

This installs runtime dependencies (`aiosqlite`, `fastmcp`, `httpx`,
`python-dotenv`) and development tools (`pytest`, `pytest-asyncio`,
`respx`, `ruff`, `mypy`).

## Configure

All settings are read from environment variables. An optional local
`.env` file is honoured via `python-dotenv` and ignored by version
control.

| Variable | Required | Purpose | Default |
|----------|----------|---------|---------|
| `INTERVALS_API_KEY` | yes | Personal API key for Intervals.icu | — |
| `INTERVALS_API_BASE_URL` | no | API base URL | `https://intervals.icu/api/v1` |
| `PACEBASE_TIMEZONE` | no | Athlete IANA timezone for daily wellness and date-window math | `UTC` |
| `PACEBASE_DATABASE_PATH` | no | SQLite database file path | `./pacebase.db` |
| `PACEBASE_LOG_LEVEL` | no | Operational log level | `INFO` |
| `PACEBASE_BOOTSTRAP_OLDEST` | no | Optional earliest calendar date (`YYYY-MM-DD`) for the first sync. Must be today or earlier | athlete-local today minus 10 calendar years |

Copy `.env.example` to `.env` and set `INTERVALS_API_KEY`. Secrets are
never logged, printed, or written to stdout. The `Settings.__repr__`
redacts the API key.

`PACEBASE_BOOTSTRAP_OLDEST` controls the earliest date fetched on the
first sync. When unset, the planner uses the athlete-local today
minus 10 calendar years as the bootstrap window. A future date raises
`ConfigurationError` before any HTTP call; an unparseable value raises
the same error. The setting only affects the first run; subsequent
runs use a 7-day incremental overlap based on the most recent
terminal-completed sync run.

## Sync

Pacebase does not own scheduling. An external scheduler invokes:

```bash
pacebase sync
```

This command:

1. Opens the SQLite database and applies pending migrations.
2. Computes one shared athlete-local date window via
   `DateWindowPlanner`. The window combines the configured
   `PACEBASE_BOOTSTRAP_OLDEST` (or a 10-year fallback) for the first
   run with a 7-day overlap from the most recent terminal completion
   for subsequent runs.
3. Sends `?oldest=YYYY-MM-DD&newest=YYYY-MM-DD` to the Intervals
   activity and wellness list endpoints using that window. The query
   strings include the dates in fixed order and use the athlete's
   configured timezone.
4. Persists each response atomically: raw payload (immutable),
   normalized projection, and cursor advance happen in one
   transaction. The cursor advances only when the provider returns a
   real token; the literal `page-complete` sentinel is never stored.
5. Writes `sync_runs` so a subsequent invocation can advance the
   terminal-completion baseline.

Exit codes:

- `0` — clean success.
- `1` — provider-wide, authentication, or database failure. Cursor is
  not advanced.
- `2` — partial failure. One or more source records were malformed and
  were retained as raw payloads but skipped from the projection.

The JSON-formatted `SyncOutcome` summary is written to stdout; all
operational logs go to stderr.

### External scheduler examples

Cron (run every 30 minutes):

```cron
*/30 * * * * cd /srv/pacebase && uv run pacebase sync >> /var/log/pacebase-sync.json 2>> /var/log/pacebase-sync.log
```

systemd timer — see your distribution's `systemd.timer(5)` documentation.

## Serve (MCP stdio)

```bash
pacebase serve
```

The MCP server runs over stdio (FastMCP's default transport). No HTTP
listener is started. Available read tools:

| Tool | Returns |
|------|---------|
| `get_recent_activities(days, sport?)` | List of recent activities within an athlete-local window |
| `get_activity(activity_id, include_streams?)` | Single activity detail, optionally with retained HR/pace streams (runs only) |
| `get_daily_wellness(start, end)` | Daily wellness records in a date range |
| `get_training_summary(start, end)` | 7-day and 28-day volume metrics |
| `get_recovery_status(date?)` | Latest measurements, 28-day baselines, deviations, calculation method, insufficient-data flag |
| `get_trail_race_readiness(race_date, distance_m, elevation_gain_m)` | Score, probability band, and training context for an upcoming trail race (90-day non-calibrated heuristic) |
| `get_training_readiness(date?)` | Combined recovery measurements and training context for a target date |
| `assess_session_load(activity_type, distance_m?, duration_s?, elevation_gain_m?, planned_week_run_distance_m?)` | Weekly projection and comparable prior activities for a proposed session |

Every response includes `schema_version="1.0"` (basic tools) or
`"1.1"` (trail readiness tools) and reports nullable fields as `null`
where data is absent. Recovery results contain measurements, baselines,
deviations, and method only — never diagnosis, prescription, or medical
advice. Trail readiness tools use a non-calibrated heuristic and
explicitly state they are not medical or training prescriptions.

## Schedule (user systemd)

```bash
uv run pacebase install-systemd
```

This writes two unit files (`pacebase-sync.service` and
`pacebase-sync.timer`) to `~/.config/systemd/user/`, reloads the user
manager, and enables the timer with `--now`. The timer activates the
service every 30 minutes (`OnUnitActiveSec=30m`) with batch jitter
of up to one minute (`AccuracySec=1m`). No `Persistent=` directive
is set, so missed intervals (machine off, user session inactive)
do not catch up — stale data is preferred over duplicate ingestion
from backlog.

The installer resolves four absolute paths at install time:

| Path | Source |
|------|--------|
| WorkingDirectory | Current checkout (`Path.cwd().resolve()`) |
| EnvironmentFile | `<checkout>/.env` (must exist; pre-condition check) |
| ExecStart | Absolute `uv` executable (`shutil.which("uv")`) |
| Unit directory | `~/.config/systemd/user/` (created with `mkdir -p`) |

If any of these cannot be resolved, the installer exits non-zero
without writing unit files or invoking `systemctl`. The `.env` file
contents are never echoed or logged.

Because the unit files embed absolute paths, the installer must be
re-run after moving the checkout to a new location. After moving the
checkout, simply run `pacebase install-systemd` again from the new
checkout root.

Inspect the running timer and inspect recent runs:

```bash
systemctl --user status pacebase-sync.timer
journalctl --user -u pacebase-sync.service
```

To remove the timer manually, delete the two unit files from
`~/.config/systemd/user/` and run `systemctl --user daemon-reload`.

## Trail readiness boundary

Consumer owns GPX download/parse and weather lookup. Pacebase accepts
only normalized route facts (distance_m, elevation_gain_m) and stores
neither race nor plan state. Suitability and probability range are
deterministic non-calibrated heuristics with explicit evidence and
missingness — not finish guarantees, diagnosis, or prescriptions. Consumer
owns recommendations, plan changes, notifications, and approvals.

## Data safety boundary

- Raw provider JSON is retained immutably with fetch time and
  response cursor provenance for every sync.
- Identities are `(source, external_id)`. Re-running a sync is
  idempotent.
- Missing provider metrics remain `null`. They never default to zero.
- Sync cursors advance only after successful page persistence.
- Secrets are redacted from logs, error messages, and CLI output.

## Verification

Run the full offline verification stack:

```bash
uv run pytest -q
uv run ruff format --check .
uv run ruff check .
uv run mypy src
```

Performance tests seed 10,000 deterministic activities and assert each
read tool returns in under one second. No live Intervals requests are
made — every test uses fixtures or a fake source adapter.

## Repository layout

```
src/pacebase/
├── domain/        # Frozen dataclasses, error types
├── ports/         # Protocol interfaces (no adapter imports)
├── analytics/     # Pure deterministic calculations
├── application/   # SyncService and QueryService
├── adapters/
│   ├── intervals/ # Authenticated HTTP + provider mapping
│   ├── sqlite/    # Schema, repositories, migrations
│   └── mcp/       # FastMCP stdio tool registrations
├── config.py      # Env-var configuration with secret redaction
└── cli.py         # argparse entry point: sync and serve
```
