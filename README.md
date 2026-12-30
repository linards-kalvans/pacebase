# Pacebase

Vendor-neutral personal fitness ingestion and data-serving platform.

```text
Intervals.icu or Garmin Connect → raw payloads + normalized SQLite → deterministic analytics → MCP stdio
```

Pacebase pulls training and wellness data from Intervals.icu or Garmin Connect, persists
immutable raw payloads with provenance, normalizes them into indexed
SQLite tables, computes deterministic recovery and volume analytics at
read time, and serves fitness-domain reads and local state writes over
FastMCP stdio. The normal CLI runtime registers 80 tools: 15 always-available
reads, 43 tools gated by the planning service, 4 activity feedback tools, and
4 deterministic workout matching and explicit link tools, plus one each for
adherence, coaching context, and versioned session-load projection, and eleven
Phase 3 performance, race-preparation, result-linkage, result-correction and
retraction, retrospective and progress-report tools.

## Install

Pacebase targets Python 3.14+ on Linux. The recommended workflow uses
`uv`:

```bash
uv sync
```

This installs runtime dependencies (`aiosqlite`, `defusedxml`,
`fastmcp`, `garmin-fit-sdk`, `gpxpy`, `httpx`, `pydantic`, `python-dotenv`) and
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
| `PACEBASE_SOURCE` | no | Active provider for sync, reimport and serve | `intervals` |
| `GARMIN_PERSONAL_API_KEY` | Garmin only | Garmin Connect Personal API key | — |
| `INTERVALS_API_KEY` | Intervals only | Personal API key for Intervals.icu | — |
| `INTERVALS_API_BASE_URL` | no | API base URL | `https://intervals.icu/api/v1` |
| `PACEBASE_TIMEZONE` | no | Athlete IANA timezone for daily wellness and date-window math | `UTC` |
| `PACEBASE_DATABASE_PATH` | no | Base SQLite path. Garmin adds `.garmin` before the extension | `./pacebase.db` |
| `PACEBASE_LOG_LEVEL` | no | Operational log level | `INFO` |
| `PACEBASE_BOOTSTRAP_OLDEST` | no | Optional earliest calendar date (`YYYY-MM-DD`) for the first sync. Must be today or earlier | 10 years for Intervals, 30 days for Garmin |
| `PACEBASE_GENERIC_HRV_TYPE` | no | Measurement type (`sdnn` or `rmssd`) to label the provider's untyped `hrv` value when no explicit SDNN field is present. Unset keeps it untyped | — |

Copy `.env.example` to `.env` and set the selected provider key. Secrets are
never logged, printed, or written to stdout. The `Settings.__repr__`
redacts the API key.

`PACEBASE_BOOTSTRAP_OLDEST` controls the earliest date fetched on the
first sync. When unset, the planner uses the athlete-local today
minus 10 calendar years for Intervals or minus 29 days for Garmin. A future date raises
`ConfigurationError` before any HTTP call; an unparseable value raises
the same error. The setting only affects the first run; subsequent
runs use a 7-day incremental overlap based on the most recent
terminal-completed sync run.

`PACEBASE_GENERIC_HRV_TYPE` labels Intervals.icu's untyped `hrv` field
as a known HRV measurement type, so recovery baselines compare like with
like. Accepted values are `sdnn` and `rmssd` (case-insensitive). When
unset, generic `hrv` values stay untyped and are never mixed with typed
baselines. An explicit `hrvSDNN`/`hrv_sdnn` field always takes
precedence, including a reported zero; malformed values still fail as
before. On an upsert, an incoming NULL `hrv_type` preserves the stored
type, while an incoming non-NULL type replaces it. That preservation is
unconditional: a later untyped measurement that changes the stored `hrv`
value inherits the previous type, so it can be mislabeled if the provider
changed measurement provenance. Correct affected rows outside a sync if
that risk is unacceptable.

## Try Garmin Connect

Generate a [Personal API key](https://developer.garmin.com/gc-developer-program/personal/personal-api/)
for your own non-commercial use. Store it as `GARMIN_PERSONAL_API_KEY` in the
environment or a private `.env` file. Replace the key before it expires. See the [Garmin FAQ](https://developer.garmin.com/gc-developer-program/personal/personal-faq).

Pacebase reuses the bearer token for up to 23 hours across runs. It stores the
token in plaintext in an owner-only file (0600) under `~/.cache/pacebase-garmin/`
(0700), scoped by a fingerprint of the API key. Keep this directory private.
A 401 on a data request triggers one fresh token exchange and one retry.
For HTTP 429 or server errors, Pacebase saves Garmin's `Retry-After` deadline
in the same directory. Delays over 60 seconds end the current request.
Runs during the cooldown report a transport failure without contacting Garmin.

To test the last 30 athlete-local dates without changing the existing timer,
run these commands from the same directory as your usual sync. The blank
bootstrap setting overrides any older start date in `.env`.

```bash
uv sync --locked
PACEBASE_SOURCE=garmin PACEBASE_BOOTSTRAP_OLDEST= uv run pacebase sync
PACEBASE_SOURCE=garmin uv run pacebase serve
```

With the default configuration, Garmin uses `pacebase.garmin.db` beside
`pacebase.db`. All state, including local plans and feedback, stays in
its original file. Each process reads one database. Compare the same dates
in both databases before changing the scheduled provider. Check activity
counts, duration, distance, stream coverage, missing wellness dates and HRV.
Use `PACEBASE_SOURCE=garmin uv run pacebase reimport --start YYYY-MM-DD --end YYYY-MM-DD`
for older dates. To switch permanently, set `PACEBASE_SOURCE=garmin` in
the environment for both sync and serve and restart the MCP process.
Set it back to `intervals` to return to the existing Intervals data.

Garmin sync uses [Personal API](https://developer.garmin.com/gc-developer-program/personal/swagger-docs/)
activity search and up to 30 days per wellness batch. It joins daily summaries,
sleep, overnight HRV, weight and running VO₂ max by calendar date. Garmin's
`restingValue` may fall back to the absolute minimum HR. Garmin overnight HRV uses the series
identifier `garmin_overnight_average`. Daily wellness and recovery status return
`hrv_type`. Recovery quality and coaching context expose `hrv.metric_type`
inside recovery quality, with a baseline restricted to matching observations
from earlier dates in the 28-day window. Garmin does not specify RMSSD or SDNN
for this field. See [API coverage and gaps](docs/garmin-api-coverage.md).
Garmin training load is stored separately from Intervals load.
Readiness and perceived effort stay missing.
Run pace is seconds per kilometre derived from recorded speed. Unsupported
or corrupt activity files produce a partial result and preserve prior samples.

Keep the database and backups private. Each sync appends original responses,
including downloaded run files that may contain GPS tracks. Repeated overlap
downloads can increase disk usage. Monitor it before enabling frequent syncs.

## Garmin measurements

MCP schema `3.0` exposes 98 extended fields from SQLite schemas v15 and v16.
Restart the stdio process to pick up the new response fields. The same
contract applies to every source. Missing measurements return `null` and
reported zeroes are preserved.

- `get_recent_activities` and `get_activity` include all 29 extended activity fields
  directly on each activity. `get_daily_wellness` includes all 69 extended daily fields.
  Sleep stages use seconds and total sleep duration uses hours.
- Training history, summaries, readiness, session load and reports use
  `garmin_training_load` and its sample counts. The old `training_load`
  column is never used as a fallback. Window totals use
  `all_garmin_training_load` and training context uses `non_run_garmin_training_load_28d`.
- `get_training_summary` includes mean aerobic and anaerobic training effects
  with sample counts under `volume.days_7` and `volume.days_28`. Moderate
  and vigorous minutes include totals, observed days and averages per observed day.
- `get_recovery_status` and the recovery section of `get_training_readiness`
  expose `garmin_metrics` for all 56 numeric daily fields. Each entry gives the
  latest observation, mean of earlier observations in the 28-day window,
  deviation, sample count and missing days. The sleep quality label remains
  available on daily records. `get_data_quality` counts missing fields by dataset.
- Activity `perceived_effort`, feedback `provider_perceived_effort` and daily
  `readiness` have been removed. Local `session_rpe` and calculated readiness
  remain available.

| Table | Measurements |
| --- | --- |
| `activities` | Moving and elapsed seconds, descent, calories, steps, stride length in cm, laps, activity VO₂ max, top speed and seconds in HR zones 1–5 |
| `daily_wellness` | Garmin HRV status and feedback, sleep start/end in UTC, nap seconds, sleep component scores and qualifiers |
| `daily_wellness` | Active/resting calories, daily HR extremes, floors, hydration in ml, stress durations in ms, weight range, change, count and individual `weight_entries` |
| `activities` | `garmin_training_load`, aerobic and anaerobic training effect, training effect label, Body Battery change |
| `activities` | Average and maximum running cadence (steps/min), average, maximum and normalized power (watts), average ground contact time (ms) and vertical oscillation (mm) |
| `activities` | Average, minimum and maximum respiration (breaths/min) |
| `daily_wellness` | Steps, moderate and vigorous minutes separately, Body Battery minimum, maximum, charged, drained and latest values |
| `daily_wellness` | Deep, light, REM, awake and unmeasurable sleep (seconds), awake count, average sleep stress and overall quality qualifier |
| `daily_wellness` | Overnight five-minute HRV high, weekly mean and three baseline bounds alongside the existing overnight average |
| `daily_wellness` | Daily and sleep respiration (breaths/min), daily average, minimum and latest SpO₂, and sleep average, minimum and maximum SpO₂ (percent) |

Garmin activity summaries take precedence. Vertical oscillation is converted
from centimetres to millimetres. When a running summary lacks contact time or
oscillation, Pacebase uses the FIT session average, then the arithmetic mean
of available positive record samples from a single session. It does not
estimate these values from cadence or speed. The provider-specific load stays
in `garmin_training_load` so it cannot change the Intervals `training_load` series.

Sync and reimport populate the new columns automatically. To populate older
dates on an existing Garmin installation, first back up the database, then
run the following offline command between syncs using the actual Garmin path.

```bash
uv run python -m pacebase.backfill pacebase.garmin.db
```

This replays stored responses in reverse insertion order, taking the newest
valid summary per activity or day and the newest decodable run file per
activity. It applies pending schema migrations and updates the measurement
columns in a single data transaction. It leaves raw history, local plans,
stream samples and sync watermarks intact. If a sync appends raw records
during processing, the update stops and can be retried.

Add `--summaries-only` to skip FIT decoding and retain previously imported
running dynamics when summaries omit them. Historical Garmin weights above
1,000 are interpreted as grams and converted to kilograms. Weight deltas
use the corresponding measurement's scale. An archived day with exactly one
weigh-in can use the latest entry when the full list is absent.

### Garmin details

See [multisport storage and historical sync](docs/garmin-api-coverage.md#multisport-rollout-and-contract-review) for schema 18, sport-specific FIT records and VO₂ max.


With `PACEBASE_SOURCE=garmin`, back up the Garmin database before upgrading.
Read the [schema 17 rollout, rollback and MCP contract](docs/garmin-api-coverage.md#run-execution-and-rollout).
The first two commands below run offline without an API key. Replay updates
stored types and FIT projections. Dry run reports gaps without saving changes.
Use the base database path in settings. Pacebase adds the Garmin suffix.

```bash
uv run pacebase garmin-replay
uv run pacebase garmin-details --start 2026-11-24 --end 2026-12-21 --dry-run
uv run pacebase garmin-details --start 2026-11-24 --end 2026-12-21 --max-requests 50
```

Scheduled CLI sync refreshes the sport hierarchy and, after core success,
observes heart rate zones. It refreshes recent activity details and daily
charts for today and yesterday and repairs up to 20 additional missing
resources newest first within the bootstrap window. Run files and attached
workouts share this budget. Each successful resource commits separately.
Detail transport errors return exit code 2 and preserve core progress.
Request counts exclude authentication and transport retries.

Repeat the date-range command to resume. Add `--refresh-empty` to include
empty responses or `--refresh` to request everything in the range, including
originals and unsupported resources. Reimport refreshes its requested dates.

- `get_run_execution(activity_id, offset=0, limit=200)` returns a page of
  recorded samples, laps, pauses, zone sources and workout execution.
- `get_activity` returns `activity.garmin_detail` with selected measurements
  and Garmin split summaries. An unfetched detail is null.
- `get_daily_wellness(start, end, include_intraday=true)` accepts up to seven
  inclusive days when requesting charts. The top-level `intraday` mapping
  contains fetched dates only. Empty series have zero samples and null statistics.
  HR and Body Battery pairs use epoch milliseconds. Garmin HRV timestamps
  identify local or GMT time by field name.
- Statistics are sample counts, extrema and unweighted means. Garmin returns
  Body Battery extrema from 144 intervals per day. Their mean describes these
  samples and is not a time-weighted average. HRV chart readings are separate
  from Garmin's nightly average.
- `get_training_summary` includes reported activity means, totals for additive
  fields such as HR zone seconds, and daily totals and observed-day averages
  for calories, hydration, stress duration, floors and naps.

## Sync

Pacebase does not own scheduling. An external scheduler invokes:

```bash
pacebase sync
```

This command:

1. Opens the SQLite database and applies pending migrations.
2. Computes one shared athlete-local date window via
   `DateWindowPlanner`. The window combines the configured
   `PACEBASE_BOOTSTRAP_OLDEST` (or the provider default) for the first
   run with a 7-day overlap from the most recent terminal completion
   for subsequent runs.
3. Requests activity and wellness pages from the selected provider for that window.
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
7,37 * * * * cd /srv/pacebase && uv run pacebase sync >> /var/log/pacebase-sync.json 2>> /var/log/pacebase-sync.log
```

systemd timer — see your distribution's `systemd.timer(5)` documentation.

## Serve (MCP stdio)

```bash
pacebase serve
```

The MCP server runs over stdio (FastMCP's default transport). No HTTP
listener is started. The factory accepts optional `planning_service`,
`activity_feedback_service`, `workout_matching_service`,
`plan_adherence_service`, `coaching_context_service`,
`session_load_service`, and `performance_service` arguments — when omitted the
server exposes only the fifteen read tools below; the CLI runtime supplies all
seven, for 80 tools in total. The planning
service gates the planning, typed-goal, athlete-state, partial-feedback,
lifecycle, and revision tools (forty-three). The activity feedback service adds the
four local feedback tools described below; the matching service adds
deterministic match suggestions and explicit activity-link tools.
The remaining services register one read tool each:
`get_plan_adherence`, `get_coaching_context`, and `assess_session_load_v2`.
The performance service adds eleven Phase 3 analytics and result tools:
`get_activity_analysis`, `get_intensity_distribution`, `get_fitness_trends`,
`get_personal_bests`, `get_race_course_analysis`,
`get_race_preparation_evidence`, `link_race_result`,
`correct_race_result`, `retract_race_result`,
`get_race_retrospective`, and `get_progress_report`.
See the [Phase 2 contracts](docs/coaching-v2-phase-2-contracts.md) for plan
lifecycle, revisions, matching and feedback, the
[Phase 2c contracts](docs/coaching-v2-phase-2c-contracts.md) for context,
adherence and session-load projections, and the
[Phase 3 contracts](docs/coaching-v2-phase-3-contracts.md) for workout,
intensity, trend, benchmark, race-course, preparation, result-linkage,
result-correction, retraction, retrospective and progress-report analytics,
including examples and limitations.
Weekly context includes today's workouts, upcoming key sessions and capped
weekly targets. Adherence distinguishes observed values from exact weekly
target actuals when provider coverage or manual completion history is
uncertain. Session-load projections report ambiguous flexible-workout overlap
instead of inferring activity matches. Context also adds recovery quality,
data freshness, recent local activity feedback and bounded goal progress.
Historical requests do not reconstruct prior edits to local state.

### Read tools (always available)

| Tool | Returns |
|------|---------|
| `get_recent_activities(days, sport?, category?)` | List of recent activities within an athlete-local window; `sport` filters by exact raw type, `category` by derived sport category (`running`, `cycling`, `swimming`, `strength`, `walking_hiking`, `other`) |
| `get_activity(activity_id, include_streams?)` | Single activity detail with raw `activity_type` and derived `category`; optionally with retained HR/pace streams (running-category activities, road and trail runs) |
| `get_daily_wellness(start, end)` | Daily wellness records in a date range |
| `get_training_summary(start, end)` | Schema 3.0 with 7-day and 28-day per-category metrics ending at `end`, both clipped to the inclusive `start`/`end` query range. Neither is a full rolling window if `start` falls inside it. |
| `get_recovery_status(target_date?)` | Latest measurements, 28-day baselines, deviations, calculation method, legacy insufficient-data flag |
| `get_trail_race_readiness(race_date, distance_m, elevation_gain_m)` | Evidence score, confidence, limiting factors and training context for a race 1–62 local days ahead (90-day non-calibrated heuristic) |
| `get_training_readiness(target_date?)` | Same recovery calculation plus training context for a target date |
| `assess_session_load(activity_type, distance_m?, duration_s?, elevation_gain_m?, planned_week_run_distance_m?)` | Weekly projection and comparable prior activities for a proposed session |
| `get_period_training_summary(start, end)` | Exact inclusive calendar interval, with provider coverage |
| `get_rolling_training_summary(as_of?, windows?)` | Full trailing windows; defaults to 7 and 28 days |
| `get_training_history(start, end, group_by?)` | Calendar week or month buckets, including empty and partial periods |
| `get_athlete_summary(as_of?, lookback_days?)` | Covered historical weekly statistics and recovery quality |
| `get_recovery_quality(target_date?)` | Per-metric freshness, baseline, provenance and compatible HRV reference |
| `get_data_quality(as_of?)` | As-of observations and separately labeled current sync metadata |
| `get_trail_race_evidence(race_date, distance_m, elevation_gain_m)` | Evidence-only alternative without legacy probability fields |

See the [Phase 1 contract reference](docs/coaching-v2-phase-1-contracts.md)
for exact signatures, limits, examples, compatibility and missingness.

### Planning tools (available when `planning_service` is provided)

#### Goals (5)

| Tool | Signature | Returns |
|------|-----------|---------|
| `create_goal` | `event, target_date, distance_m, ascent_m, status, gpx_xml?` | Nullable distance and ascent are required arguments; GPX values override caller values; GPX input hard-capped at 25 MiB |
| `update_goal` | `goal_id, event?, target_date?, distance_m?, ascent_m?, status?, gpx_xml?` | Updated goal; same compact shape |
| `delete_goal` | `goal_id` | `{"id": X, "deleted": true}` |
| `get_goal` | `goal_id, include_route?` | Compact goal; opt-in `gpx_route_geojson` when `include_route=true` |
| `list_goals` | `status?, limit?, offset?` | `{"schema_version": "1.0", "goals": [...]}`; soft-deleted hidden; limit 1–100 |

#### Plans (5)

| Tool | Signature | Returns |
|------|-----------|---------|
| `create_training_plan` | `title, description, weeks, goal_ids` | Nullable description is required; nested Monday-anchored weeks |
| `update_training_plan` | `plan_id, title, description, weeks, goal_ids` | Replaces nested structure atomically |
| `delete_training_plan` | `plan_id` | `{"id": X, "deleted": true}` |
| `get_training_plan` | `plan_id` | Plan with weeks and goal links |
| `list_training_plans` | `limit?, offset?` | `{"schema_version": "1.0", "plans": [...]}`; limit 1–100 |

#### Feelings (5 legacy + 2 versioned)

| Tool | Signature | Returns |
|------|-----------|---------|
| `record_subjective_feeling` | `energy, sleep_quality, soreness, stress, motivation, note?, timestamp?` | Legacy full call; all five ratings are required; `schema_version: "1.0"`; omitted timestamp uses athlete-zone now |
| `update_subjective_feeling` | `feeling_id, energy?, sleep_quality?, soreness?, stress?, motivation?, note?, timestamp?` | Legacy partial update; omitted fields keep their value and cannot be cleared |
| `delete_subjective_feeling` | `feeling_id` | `{"id": X, "deleted": true}` |
| `get_subjective_feeling` | `feeling_id` | Feeling; `RuntimeError` when missing |
| `list_subjective_feelings` | `start?, end?, limit?, offset?` | `{"schema_version": "1.0", "feelings": [...]}`; ISO datetime window; limit 1–100 |
| `record_subjective_feeling_v2` | `energy?, sleep_quality?, soreness?, stress?, motivation?, note?, timestamp?, idempotency_key?` | Partial or full observation with `schema_version: "2.0"`; at least one rating or non-blank note is required |
| `update_subjective_feeling_v2` | `feeling_id, patch` | Explicit-null clear patch with `schema_version: "2.0"` |

Ratings are optional integers 1–5; unknown ratings stay `null` and are
never backfilled with 3. Higher `energy`, `sleep_quality` and
`motivation` mean more/better; higher `soreness` and `stress` mean
more/worse. Notes are stored as free text and never converted into
numeric scores. Multiple records per day are allowed.

`record_subjective_feeling_v2` accepts a client `idempotency_key`. A
retry with the same key and canonical request returns the original row
and timestamp (including when the timestamp was omitted), while a
different request under the same key raises a conflict. Keys are
single-use for the life of the database: retrying after the feeling was
deleted raises a conflict rather than resurrecting deleted feedback.

`update_subjective_feeling_v2` uses patch semantics: omitted keys keep
their value, a present `null` clears a rating or note, and the timestamp
cannot be cleared. Clearing the last remaining observation is rejected.
Legacy read tools (`get_subjective_feeling`, `list_subjective_feelings`)
still return `schema_version: "1.0"`; for partial rows created through
the v2 tool, omitted ratings appear as `null`.

Typed goal, progress, profile and constraint tools are listed with exact
arguments and examples in the [contract reference](docs/coaching-v2-phase-1-contracts.md).

#### Activity feedback (4, when `activity_feedback_service` is provided)

| Tool | Signature | Returns |
|------|-----------|---------|
| `record_activity_feedback` | `activity_source?, external_activity_id?, planned_workout_id?, untracked?, session_rpe?, perceived_difficulty?, enjoyment?, discomfort_notes?, notes?, idempotency_key?` | Local feedback with `schema_version: "3.0"`; requires a stable activity identity or `untracked=True` plus a planned workout; at least one observation is required |
| `update_activity_feedback` | `feedback_id, patch` | Explicit-null clear patch; omitted keys keep their value; identity and untracked mode are immutable |
| `get_activity_feedback` | `feedback_id` | One record plus `recorded_activity_found` and `planned_workout_found` |
| `list_activity_feedback` | `activity_source?, external_activity_id?, planned_workout_id?, limit?, offset?` | `{"schema_version": "3.0", "feedback": [...]}` newest first; limit 1–100 |

Feedback is local and independent of provider data. `session_rpe` is a
0–10 integer, `perceived_difficulty` and `enjoyment` are 1–5 integers,
and `discomfort_notes`/`notes` are free text. Feedback is keyed by
`(activity_source, external_activity_id)`, so reimports do not detach it,
and a record whose activity or planned workout is missing is still
readable with the matching `*_found` flag set to `false`. At most one
feedback record exists per recorded activity and per untracked planned
workout. The planned-workout link is mutable but must reference an
existing workout when changed; an unchanged link to a deleted workout
does not block corrections. `record_activity_feedback` supports an
optional idempotency key: the same key and request return the original
row, a different request is a conflict. There is no feedback delete
tool; clear fields with `update_activity_feedback`.

### Response format

[Garmin measurement reads](#garmin-measurements), activity feedback,
coaching context, activity analysis and progress reports use schema `3.0`.
Other tools retain their own versions. Legacy planning tools use
`schema_version: "1.0"`; deletion acknowledgements contain only `id` and
`deleted`. List responses wrap as
`{"schema_version": "<tool-specific>", "<kind>": [...]}`.
Compact responses strip raw `gpx_xml` and `route` fields; the raw GPX
XML is never exposed. Nullable fields are reported as `null` where
data is absent.

Recovery uses the inclusive athlete-local interval `[target_date - 27 days,
target_date]`; omitting `target_date` uses the athlete-local current day.
Each metric takes its latest non-null measurement and averages only its
earlier non-null measurements within that same interval. A missing value
or baseline is `null`, as is the deviation when either is unavailable.
HRV is in ms, resting heart rate in bpm, and sleep in hours. The current
Intervals projection marks explicit `hrvSDNN` or `hrv_sdnn` as SDNN; generic `hrv` and
legacy rows remain type-unknown. Use `get_recovery_quality` for type-safe
baselines and references instead of assuming all values are RMSSD.
The legacy `sample_count` is the maximum of the per-metric counts, each
including its latest value. `insufficient_data` is true when that maximum
is below 14; false does not imply that every metric has a useful baseline.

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
service at minutes 07 and 37 of each hour (`AccuracySec=1m`), plus five
minutes after boot. The existing `Persistent=true` setting allows a catch-up
activation after downtime. To update an existing installation without replacing
a customized service, change the timer's calendar line to `OnCalendar=*:07,37`,
then run `systemctl --user daemon-reload` and `systemctl --user restart pacebase-sync.timer`.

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

The readiness tool accepts normalized route facts (`distance_m`,
`elevation_gain_m`) and does not change any stored race or plan. Use
`evidence_score`, `confidence`, `limiter`, counts and `missing_data`.
`probability_lower_percent` and `probability_upper_percent` are deprecated
heuristic bounds retained for compatibility. **They are not finish
probabilities.** Race goals can be stored outside the tool's 1–62 day horizon.
The consumer owns recommendations, plan changes, notifications and approvals.

## Data safety boundary

- Raw provider JSON is retained immutably with fetch time and
  response cursor provenance for every sync.
- Identities are `(source, external_id)`. Re-running a sync is
  idempotent.
- Missing provider metrics remain `null`. They never default to zero.
- Sync cursors advance only after successful page persistence.
- Secrets are redacted from logs, error messages, and CLI output.

### SQLite backup, restore, and reimport

Backups contain personal data, including GPX and subjective notes. Keep
them private and outside version control. Use SQLite's backup API rather
than copying a live database file: committed records may still be in the WAL.
Run the following from the checkout with the same configuration as the
deployment. It uses the Python standard library and writes to a new private
directory under your home directory (change `dir` to a trusted backup volume
if desired).

```bash
uv run python - <<'PY'
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile

from pacebase.config import load_settings

source = load_settings().database_path.resolve(strict=True)
directory = Path(tempfile.mkdtemp(prefix="pacebase-backup-", dir=Path.home()))
snapshot = directory / "pacebase.db"
with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
    with closing(sqlite3.connect(snapshot)) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise SystemExit("Snapshot failed integrity check; do not restore it.")
        if dst.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise SystemExit("Snapshot failed foreign-key check; do not restore it.")
print(snapshot)
PY
```

To restore, keep the backup untouched. Copy the closed, validated snapshot
into a **new private directory**, then open that copy in an isolated MCP
process with `PACEBASE_DATABASE_PATH` set to its absolute path. Verify that
goals, linked plans and feelings are present. Before switching over, stop
all existing sync and MCP writers; reconfigure both to use the verified
copy and restart. Keep the original database and sidecars for rollback.

For source corrections, after taking a backup, run for example:

```bash
pacebase reimport --start 2025-01-01 --end 2025-12-31
```

Both dates are inclusive athlete-local dates; start must not exceed end,
and end must not be in the future. Reimport upserts by stable source identity,
appends raw payloads and preserves local state and scheduled sync cursors and
watermarks. It does not prune records absent from the provider, and a failure
can leave earlier pages or datasets persisted. Check the JSON outcome and exit
code (0 clean, 1 provider failure, 2 partial or invalid range). A new source-only
bootstrap cannot reconstruct local goals, GPX, plans, profile or feelings.
Logical coaching-only export/import is not implemented.

Runtime startup automatically migrates SQLite through schema v16. Schema v11
repairs the dataset attempt failure column: a v10 database that carries
`dataset_sync_attempts.error_summary` is renamed to `error_reason` with its
stored values intact, a normal v10 database with `error_reason` is left
unchanged, and an ambiguous shape (both columns or neither) fails startup
without changing the schema or version. Column names are compared with
SQLite's ASCII-only case folding. Later migrations stay additive: v12 adds the
explicit race-result table, v13 adds separable official goal measurements, and
v14 adds nullable race-result correction/retraction provenance plus the
reported-result retry ledger. Schema v15 adds 15 nullable activity columns and
33 nullable daily wellness columns. Schema v16 adds 14 activity columns, 36 wellness columns and a detail table for [Garmin measurements](#garmin-measurements).
Take a validated snapshot before
upgrading; rollback means stopping writers and restoring a verified pre-upgrade
backup with the previous application version, not running a downgrade
migration. Changes after the snapshot are not retained.
See the [Phase 2 migration notes](docs/coaching-v2-phase-2-contracts.md#retention-migration-and-compatibility).

## Verification

Run the full offline verification stack:

```bash
uv run pytest -q
uv run ruff format --check .
uv run ruff check .
uv run mypy src
```

Performance tests seed 10,000 deterministic activities and exercise selected
query-service reads, including full-range history and athlete summary, against
a one-second threshold. They do not benchmark every MCP tool or goal progress.
No live provider requests are made — tests use fixtures or fake sources.

## Repository layout

```
src/pacebase/
├── domain/        # Frozen dataclasses, error types
├── ports/         # Protocol interfaces (no adapter imports)
├── analytics/     # Pure deterministic calculations
├── application/   # SyncService and QueryService
├── adapters/
│   ├── garmin/    # Personal API, FIT decoding and mapping
│   ├── intervals/ # Authenticated HTTP + provider mapping
│   ├── sqlite/    # Schema, repositories, migrations
│   └── mcp/       # FastMCP stdio tool registrations
├── config.py      # Env-var configuration with secret redaction
└── cli.py         # sync, reimport, serve and install-systemd
```
