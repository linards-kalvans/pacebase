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

This installs runtime dependencies (`aiosqlite`, `defusedxml`,
`fastmcp`, `gpxpy`, `httpx`, `pydantic`, `python-dotenv`) and
development tools (`pytest`, `pytest-asyncio`, `respx`, `ruff`, `mypy`).

`defusedxml` and `gpxpy` are required for safe GPX parsing when
planning tools upload route files. `pydantic` provides the schema
validation layer used by the planning service.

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
listener is started. The factory accepts an optional
`planning_service` argument — when omitted the server exposes only
the eight read tools below; when provided it additionally exposes
fifteen planning tools (twenty-three total).

### Read tools (always available)

| Tool | Returns |
|------|---------|
| `get_recent_activities(days, sport?, category?)` | List of recent activities within an athlete-local window; `sport` filters by exact raw type, `category` by derived sport category (`running`, `cycling`, `swimming`, `strength`, `walking_hiking`, `other`) |
| `get_activity(activity_id, include_streams?)` | Single activity detail with raw `activity_type` and derived `category`; optionally with retained HR/pace streams (running-category activities, road and trail runs) |
| `get_daily_wellness(start, end)` | Daily wellness records in a date range |
| `get_training_summary(start, end)` | Schema 2.0: 7-day and 28-day per-category activity count, distance, duration, elevation, and load; all-activity count and load across categories; no mixed sport distance/duration/elevation aggregate |
| `get_recovery_status(date?)` | Latest measurements, 28-day baselines, deviations, calculation method, insufficient-data flag |
| `get_trail_race_readiness(race_date, distance_m, elevation_gain_m)` | Score, probability band, and training context for an upcoming trail race (90-day non-calibrated heuristic) |
| `get_training_readiness(date?)` | Combined recovery measurements and training context for a target date |
| `assess_session_load(activity_type, distance_m?, duration_s?, elevation_gain_m?, planned_week_run_distance_m?)` | Weekly projection and comparable prior activities for a proposed session |

### Planning tools (available when `planning_service` is provided)

#### Goals (5)

| Tool | Signature | Returns |
|------|-----------|---------|
| `create_goal` | `event, target_date, distance_m?, ascent_m?, status, gpx_xml?` | Goal with `schema_version: "1.0"`; GPX values override caller values; GPX input hard-capped at 25 MiB |
| `update_goal` | `goal_id, event?, target_date?, distance_m?, ascent_m?, status?, gpx_xml?` | Updated goal; same compact shape |
| `delete_goal` | `goal_id` | `{"id": X, "deleted": true}` |
| `get_goal` | `goal_id, include_route?` | Compact goal; opt-in `gpx_route_geojson` when `include_route=true` |
| `list_goals` | `status?, limit?, offset?` | `{"schema_version": "1.0", "goals": [...]}`; soft-deleted hidden; limit 1–100 |

#### Plans (5)

| Tool | Signature | Returns |
|------|-----------|---------|
| `create_training_plan` | `title, description?, weeks, goal_ids` | Plan with nested Monday-anchored weeks; `schema_version: "1.0"` |
| `update_training_plan` | `plan_id, title, description?, weeks, goal_ids` | Replaces nested structure atomically |
| `delete_training_plan` | `plan_id` | `{"id": X, "deleted": true}` |
| `get_training_plan` | `plan_id` | Plan with weeks and goal links |
| `list_training_plans` | `limit?, offset?` | `{"schema_version": "1.0", "plans": [...]}`; limit 1–100 |

#### Feelings (5)

| Tool | Signature | Returns |
|------|-----------|---------|
| `record_subjective_feeling` | `energy, sleep_quality, soreness, stress, motivation, note?, timestamp?` | Feeling with `schema_version: "1.0"`; omitted timestamp uses athlete-zone now |
| `update_subjective_feeling` | `feeling_id, energy?, sleep_quality?, soreness?, stress?, motivation?, note?, timestamp?` | Updated feeling |
| `delete_subjective_feeling` | `feeling_id` | `{"id": X, "deleted": true}` |
| `get_subjective_feeling` | `feeling_id` | Feeling; `RuntimeError` when missing |
| `list_subjective_feelings` | `start?, end?, limit?, offset?` | `{"schema_version": "1.0", "feelings": [...]}`; ISO datetime window; limit 1–100 |

### Response format

Every response includes `schema_version: "1.0"` (basic tools),
`"1.1"` (activity reads), `"1.2"` (trail readiness, training readiness,
and session-load tools), or `"2.0"` (training summary with category
breakdown). Planning tools all use `schema_version: "1.0"`. List
responses wrap as `{"schema_version": "<tool-specific>", "<kind>": [...]}`.
Compact responses strip raw `gpx_xml` and `route` fields; the raw GPX
XML is never exposed. Nullable fields are reported as `null` where
data is absent.

Recovery results contain measurements, baselines, deviations, and
method only — never diagnosis, prescription, or medical advice. Trail
readiness tools use a non-calibrated heuristic and explicitly state
they are not medical or training prescriptions.

### Error translation

All planning tools and read tools translate domain `ValueError` and
`NotFoundError` into a clear `RuntimeError` message — never database
or traceback details. GPX parsing failures (`InvalidGpxError`, a
`ValueError` subclass) also surface as `RuntimeError`. Pagination
parameters are enforced: `limit` must be 1–100, `offset` must be
non-negative.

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

### Destructive reimport (full historical correction)

When raw `activity_type` values in the normalized store need correction
(e.g. provider type vocabulary changed or historical data requires
re-normalization), perform a destructive reimport by hand:

> **Irreversible.** Deleting the database permanently removes all
> normalized data: activities, wellness, and run-only HR/pace streams.
> It also permanently removes all locally stored planning data — goals,
> plans, and subjective feelings. Planning data **cannot be recovered
> from Intervals**; only the provider's activities and wellness feed can
> be re-fetched. Back up the database file elsewhere first if you may
> need this data.

1. Stop the sync timer and service so no writer touches the store:
   ```bash
   systemctl --user stop pacebase-sync.timer
   systemctl --user stop pacebase-sync.service
   ```
2. Resolve the database path exactly as Pacebase does (honours the
   non-default `PACEBASE_DATABASE_PATH` env var and `.env`). This uses
   Pacebase's own configuration, so it cannot drift from what
   `pacebase sync` writes:
   ```bash
   DB_PATH="$(uv run python -c \
     'from pacebase.config import load_settings; print(load_settings().database_path)')"
   echo "$DB_PATH"
   ```
3. Remove the database together with its WAL and shared-memory sidecars.
   This is destructive — all normalized data and all planning data
   (goals, plans, subjective feelings) is lost permanently:
   ```bash
   rm -f "$DB_PATH" "$DB_PATH-wal" "$DB_PATH-shm"
   ```
4. Re-fetch from scratch from the checkout root. This re-downloads and
   re-normalizes the provider's activities and wellness within the
   configured bootstrap window; it does not restore any planning data:
   ```bash
   uv run pacebase sync
   ```
5. Restart the timer:
   ```bash
   systemctl --user start pacebase-sync.timer
   systemctl --user status pacebase-sync.timer
   journalctl --user -u pacebase-sync.service -e
   ```
6. Verify the reimport via MCP: confirm the MCP training-load tool
   reports the current provider training-load value.

Source provider data remains the origin of truth. The reimport does
not modify the provider; it re-downloads and re-normalizes from the
provider into the local store. No automatic deletion or backfill exists.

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
