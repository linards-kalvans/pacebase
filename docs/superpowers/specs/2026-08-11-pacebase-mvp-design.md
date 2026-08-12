# Pacebase MVP — Architecture Design Specification

**Date:** 2026-08-11
**Status:** Design approved; written-spec review pending
**Scope:** Implementation-ready specification for the MVP of Pacebase.

---

## 1. Purpose

Pacebase is a vendor-neutral personal fitness ingestion and data-serving platform. It ingests training and wellness data from upstream providers, normalizes it into a structured local store, computes deterministic analytics on demand, and exposes the results through a local FastMCP stdio interface.

The platform must be **unaware of any specific AI agent**. No agent prompts, memory, conversation, scheduling, coaching policy, or agent-specific tools belong in this repository.

---

## 2. MVP Requirements

| # | Requirement |
|---|-------------|
| 1 | **Source:** Intervals.icu only. |
| 2 | **Sync trigger:** Historical bootstrap + scheduled incremental sync. An external scheduler invokes `pacebase sync`; the application does not own scheduling. |
| 3 | **Runtime:** Python 3.14+, Linux-first. |
| 4 | **Tooling:** `uv` for dependency management, `pytest` for tests, `ruff` for linting, `mypy` for type checking. |
| 5 | **Storage:** SQLite. Credentials from environment variables; optional ignored `.env`; never commit or log secrets. |
| 6 | **Persisted entities:** Activities and daily wellness only. |
| 7 | **Raw payloads:** Store original provider JSON in SQLite with retrieval provenance and linkage to normalized data. |
| 8 | **Daily boundaries:** Configured athlete IANA timezone defines daily boundaries; source timestamps are retained as-is. |
| 9 | **Streams:** Retain detailed heart-rate and pace streams for **runs only**; summaries for all other activity types. |
| 10 | **Scale:** Single user, up to 10 years or 10,000 activities. Normal MCP reads complete under 1 second after sync. |
| 11 | **MCP interface:** stdio only. Required read tools: `get_recent_activities`, `get_activity`, `get_daily_wellness`, `get_training_summary`, `get_recovery_status`. |
| 12 | **Analytics:** 7/28-day distance, count, duration; 28-day HRV, resting-HR, sleep baselines with latest deviations; pace/HR efficiency trends. Calculated at read time with indexed SQLite; no materialized derived-metric tables. |
| 13 | **Out of scope:** Other providers, file imports, goals/plans/feedback, remote HTTP/auth, REST/GraphQL/UI/SDK, medical/injury advice. |

---

## 3. Architecture Overview

### 3.1 Layered Monolith — Ports and Adapters

```
┌─────────────────────────────────────────────────────────┐
│                    Outer Adapters                        │
│  ┌───────────┐  ┌───────────┐  ┌─────────────────────┐  │
│  │  CLI      │  │  FastMCP  │  │  IntervalsAdapter   │  │
│  │  (sync)   │  │  (stdio)  │  │  (HTTP → JSON)      │  │
│  └─────┬─────┘  └─────┬─────┘  └──────────┬──────────┘  │
│        │              │                    │             │
│        ▼              ▼                    ▼             │
│  ┌────────────────────────────────────────────────────┐  │
│  │              Application Services                  │  │
│  │  ┌──────────────┐    ┌──────────────────────────┐  │  │
│  │  │ SyncService  │    │ QueryService             │  │  │
│  │  │              │    │ TrainingAnalytics        │  │  │
│  │  │              │    │ RecoveryAnalytics        │  │  │
│  │  └──────┬───────┘    └───────────┬──────────────┘  │  │
│  └─────────┼────────────────────────┼─────────────────┘  │
│            │                        │                    │
│  ┌─────────▼────────────────────────▼─────────────────┐  │
│  │                Protocols (interfaces)               │  │
│  │  SourceAdapter · ActivityRepository · WellnessRepo  │  │
│  │  RawPayloadRepository · SyncStateRepository         │  │
│  └──────────────────────┬─────────────────────────────┘  │
│                         │                                │
│  ┌──────────────────────▼─────────────────────────────┐  │
│  │              Domain / Entities                      │  │
│  │  Activity · ActivityStream · DailyWellness          │  │
│  │  RawPayload · SyncRun · SyncCursor                  │  │
│  └─────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────┐
│        SQLite (storage)         │
└─────────────────────────────────┘
```

**Decision:** Use ports-and-adapters (hexagonal) layered monolith, **not** pipeline-first direct SQL and **not** event-driven queues.

**Why:** The MVP scope is small (single user, one source). A layered monolith keeps the codebase tight while enforcing dependency direction so that domain logic never imports framework code. Event-driven queues add operational complexity unnecessary at this scale.

### 3.2 Dependency Rules

```
domain ← analytics ← application ← adapters (CLI, MCP, Intervals, SQLite)
```

- Domain entities and protocol interfaces have **zero** external dependencies.
- Analytics modules depend only on domain types and repository protocols.
- Application services depend on domain, analytics, and protocols.
- Adapters (FastMCP, Intervals, SQLite) depend on everything above.
- **No** analytics or application code may import `fastmcp`, `httpx`, or raw SQL.
- MCP validates inputs and translates outputs only; it contains no SQL or analytics logic.

---

## 4. Domain Model

### 4.1 Entities

| Entity | Key Fields | Notes |
|--------|-----------|-------|
| `Activity` | `id`, `source`, `external_id`, `source_updated_at`, `type`, `start_time`, `duration`, `distance`, `elevation_gain`, `average_hr`, `max_hr`, `average_pace`, `average_speed`, `training_load`, `perceived_effort` | `source` = `"intervals"`. Identity = `(source, external_id)`. |
| `ActivityStream` | `id`, `activity_id`, `type` (`hr` \| `pace`), `timestamp`, `value` | Retained for runs only. Summary fields stored on `Activity` for non-runs. |
| `DailyWellness` | `id`, `date`, `source_updated_at`, `resting_hr`, `hrv`, `sleep_duration`, `sleep_score`, `stress`, `readiness`, `weight`, `vo2max` | One record per calendar day (athlete timezone). Missing fields are `NULL`, never default zeroes. |
| `RawPayload` | `id`, `source`, `entity_type`, `entity_external_id`, `fetch_time`, `payload_json` | Immutable once written. |
| `SyncRun` | `id`, `started_at`, `completed_at`, `status` (`started` \| `succeeded` \| `failed` \| `partial-failure`), `error_summary` | Tracks each sync invocation. |
| `SyncCursor` | `id`, `dataset`, `last_cursor_value`, `last_synced_at` | Per-dataset checkpoint for incremental sync. |

**Decision:** Missing source metrics remain explicit `NULL`, never default zeroes.

**Why:** Zeroes conflate "not reported" with "measured as zero", corrupting baseline calculations.

### 4.2 Daily Boundaries

The athlete's IANA timezone (e.g. `America/New_York`) defines daily boundaries for `DailyWellness` records. Source timestamps are retained in their original form; the `date` column on `DailyWellness` is the local calendar date.

---

## 5. Protocol Interfaces

### 5.1 SourceAdapter

```python
class SourceAdapter(Protocol):
    @property
    def capabilities(self) -> set[str]: ...

    async def sync_activities(
        self,
        start: datetime,
        end: datetime,
        cursor: str | None = None,
    ) -> AsyncIterator[Page[ActivityPayload]]: ...

    async def get_run_streams(
        self,
        external_id: str,
    ) -> RunStreams | None: ...

    async def sync_daily_wellness(
        self,
        start: datetime,
        end: datetime,
        cursor: str | None = None,
    ) -> AsyncIterator[Page[WellnessPayload]]: ...
```

### 5.2 Repositories

```python
class ActivityRepository(Protocol):
    async def upsert(self, activity: Activity) -> None: ...
    async def get_by_source_id(self, source: str, external_id: str) -> Activity | None: ...
    async def list_range(self, start: datetime, end: datetime) -> Sequence[Activity]: ...


class WellnessRepository(Protocol):
    async def upsert(self, wellness: DailyWellness) -> None: ...
    async def get_by_date(self, date: date) -> DailyWellness | None: ...
    async def list_range(self, start: date, end: date) -> Sequence[DailyWellness]: ...


class RawPayloadRepository(Protocol):
    async def record(self, payload: RawPayload) -> None: ...
    async def list_by_entity(
        self,
        source: str,
        entity_type: str,
        entity_external_id: str,
    ) -> Sequence[RawPayload]: ...


class SyncStateRepository(Protocol):
    async def start_run(self) -> SyncRun: ...
    async def checkpoint(self, run_id: int, dataset: str, cursor_value: str) -> None: ...
    async def succeed(self, run_id: int) -> None: ...
    async def fail(self, run_id: int, error: str) -> None: ...
    async def get_cursor(self, dataset: str) -> SyncCursor | None: ...
    async def update_cursor(self, dataset: str, cursor_value: str) -> None: ...
```

---

## 6. Sync Design

### 6.1 Flow

```
┌─────────────┐     ┌──────────────┐     ┌────────────────┐
│  External    │────►│  SyncService │────►│ IntervalsAdapter│
│  Scheduler   │     │              │     │                 │
│  (cron/… )   │     │              │     │                 │
└─────────────┘     └──────┬───────┘     └────────────────┘
                           │
                           ▼
              ┌────────────────────────┐
              │  1. Persist raw payload│
              │  2. Normalize          │
              │  3. Idempotent upsert  │
              │  4. Update sync_cursor │
              └────────────────────────┘
```

### 6.2 SyncService Logic

1. **Start run** — create `SyncRun` with status `started`.
2. **Obtain cursor** — read `SyncCursor` for each dataset (`activities`, `wellness`). If none exists, bootstrap from maximum historical range.
3. **Fetch pages** — invoke `SourceAdapter.sync_activities()` / `sync_daily_wellness()`.
4. **Persist raw** — store every source entity's original JSON in `RawPayload` before normalization, including fetch and request/page provenance. Atomic per-page write.
5. **Normalize** — transform provider JSON into domain entities.
6. **Upsert** — idempotent upsert by `(source, external_id)`. A newer provider modification updates the normalized projection; raw payload history is immutable.
7. **Checkpoint** — advance `sync_cursor` only after all records in a page are persisted.
8. **Stream fetch** — for run-type activities, fetch detailed HR and pace streams via `SourceAdapter.get_run_streams()`.
9. **Complete run** — transition `SyncRun` to `succeeded`, `failed`, or `partial-failure`.

### 6.3 Failure and Recovery Rules

| Failure mode | Behavior |
|-------------|----------|
| Provider-wide / auth / config / database failure | Do **not** advance cursor. Run ends as `failed`. |
| Invalid individual source record | Retain raw payload. Skip normalized projection. Record item error. Remaining page records proceed. |
| Terminal run (partial failure) | Status = `partial-failure`. Non-zero CLI exit code. |
| Network / 429 / 5xx | Bounded retries with exponential backoff. |

### 6.4 Idempotency

Identity is `(source, external_id)`. Re-running a sync with the same cursor produces identical database state. The raw payload is stored once per fetch; the normalized record is upserted.

### 6.5 Error Visibility

All user-visible errors redact secrets (API keys, tokens). MCP reports validation / not-found / insufficient-data states structurally. Recovery results report values, missingness, and calculation method — never health verdicts or advice.

---

## 7. Analytics

### 7.1 Design Principle

Analytics calculate at read time from indexed SQLite tables. No materialized derived-metric tables.

### 7.2 Metrics

| Metric | Window | Calculation |
|--------|--------|-------------|
| Activity distance | 7-day, 28-day | `SUM(distance)` from `Activity` |
| Activity count | 7-day, 28-day | `COUNT(*)` from `Activity` |
| Activity duration | 7-day, 28-day | `SUM(duration)` from `Activity` |
| HRV baseline | 28-day rolling | Mean of non-null `hrv` values |
| Resting-HR baseline | 28-day rolling | Mean of non-null `resting_hr` values |
| Sleep baseline | 28-day rolling | Mean of non-null `sleep_duration` values |
| Latest deviations | Per-day vs baseline | `current_value - baseline_mean` |
| Pace/HR efficiency trends | Over activity range | Linear regression of pace vs HR across qualifying runs |

### 7.3 Insufficient-Data Handling

When baseline windows lack sufficient data points, analytics return explicit `insufficient_data: true` with the count of available samples. Never fabricate baselines from partial data.

---

## 8. MCP Interface

### 8.1 Transport

FastMCP over stdio only. No HTTP, no WebSocket.

### 8.2 Required Read Tools

| Tool | Purpose |
|------|---------|
| `get_recent_activities` | List activities in a date range with summary fields. |
| `get_activity` | Single activity by ID, optionally including retained streams (runs only). |
| `get_daily_wellness` | Wellness records for a date range. |
| `get_training_summary` | Aggregated 7/28-day activity metrics. |
| `get_recovery_status` | Latest wellness, 28-day baselines, deviations, recent load context, calculation method, insufficient-data flag. |

### 8.3 Response Guarantees

Every MCP response includes:
- `schema_version` — structurally versioned.
- Query/period metadata — the window and parameters used.
- Source timestamps — original provider timestamps retained.
- Explicit nullable fields — `null` where data is absent, never default zeroes.

`get_activity` only includes retained streams when explicitly requested.

`get_recovery_status` includes latest wellness, 28-day baselines and deviations, recent load context, calculation method, and insufficient-data state.

---

## 9. Project Layout

```
pacebase/
├── src/
│   └── pacebase/
│       ├── domain/
│       │   ├── __init__.py
│       │   ├── activity.py          # Activity, ActivityStream
│       │   ├── wellness.py          # DailyWellness
│       │   ├── raw_payload.py       # RawPayload
│       │   ├── sync_state.py        # SyncRun, SyncCursor
│       │   └── types.py             # Shared types, enums
│       ├── protocols/
│       │   ├── __init__.py
│       │   ├── source.py            # SourceAdapter
│       │   ├── repositories.py      # ActivityRepository, WellnessRepository,
│       │   │                         # RawPayloadRepository, SyncStateRepository
│       │   └── analytics.py         # AnalyticsQueryProtocol (optional)
│       ├── analytics/
│       │   ├── __init__.py
│       │   ├── volume.py            # 7/28-day distance, count, duration
│       │   ├── recovery.py          # HRV, resting-HR, sleep baselines + deviations
│       │   └── efficiency.py        # pace/HR trends
│       ├── services/
│       │   ├── __init__.py
│       │   ├── sync_service.py      # SyncService orchestrator
│       │   └── query_service.py     # QueryService for MCP consumption
│       ├── adapters/
│       │   ├── __init__.py
│       │   ├── intervals/
│       │   │   ├── __init__.py      # IntervalsAdapter
│       │   │   └── client.py        # HTTP client, auth, pagination
│       │   ├── sqlite/
│       │   │   ├── __init__.py      # SQLiteActivityRepository, etc.
│       │   │   ├── models.py        # SQLite data-access implementation
│       │   │   └── migrations.py    # Schema migrations
│       │   └── mcp/
│       │       ├── __init__.py      # MCP server entry
│       │       ├── tools.py         # Tool registrations
│       │       └── schemas.py       # Request/response schemas
│       ├── cli/
│       │   ├── __init__.py          # CLI entry point
│       │   └── sync.py              # `pacebase sync` command
│       └── config/
│           ├── __init__.py
│           └── settings.py          # Env-var config, timezone
├── tests/
│   ├── unit/
│   │   ├── test_normalization.py    # Provider → domain transforms
│   │   ├── test_upsert_idempotency.py
│   │   ├── test_metrics.py
│   │   └── test_error_handling.py
│   ├── integration/
│   │   ├── test_migrations.py
│   │   ├── test_full_sync_fixture.py
│   │   └── test_mcp_contract.py
│   └── fixtures/
│       ├── missing_wellness.json
│       ├── revised_activity.json
│       ├── retry_failure.json
│       ├── run_streams.json
│       └── timezone_boundary.json
├── pyproject.toml
├── mypy.ini
└── .env.example                      # Template; .env is gitignored
```

---

## 10. Storage Schema

### 10.1 Tables

```sql
CREATE TABLE activities (
    id              INTEGER PRIMARY KEY,
    source          TEXT NOT NULL DEFAULT 'intervals',
    external_id     TEXT NOT NULL,
    source_updated_at TEXT,
    type            TEXT NOT NULL,
    start_time      TEXT NOT NULL,        -- ISO 8601, source timezone
    duration        INTEGER,              -- seconds
    distance        REAL,                 -- meters
    elevation_gain  REAL,                 -- meters
    average_hr      INTEGER,
    max_hr          INTEGER,
    average_pace    REAL,                 -- seconds per km (or null)
    average_speed   REAL,                 -- m/s
    training_load   REAL,
    perceived_effort INTEGER,
    UNIQUE(source, external_id)
);

CREATE TABLE activity_streams (
    id              INTEGER PRIMARY KEY,
    activity_id     INTEGER NOT NULL REFERENCES activities(id),
    type            TEXT NOT NULL CHECK(type IN ('hr', 'pace')),
    timestamp       TEXT NOT NULL,        -- ISO 8601
    value           REAL NOT NULL
);

CREATE TABLE daily_wellness (
    id              INTEGER PRIMARY KEY,
    date            DATE NOT NULL,        -- local calendar date (athlete TZ)
    source_updated_at TEXT,
    resting_hr      INTEGER,
    hrv             INTEGER,
    sleep_duration  REAL,                 -- hours
    sleep_score     REAL,
    stress          REAL,
    readiness       REAL,
    weight          REAL,                -- kg
    vo2max          REAL,
    UNIQUE(date)
);

CREATE TABLE raw_payloads (
    id              INTEGER PRIMARY KEY,
    source          TEXT NOT NULL,
    entity_type     TEXT NOT NULL,        -- 'activity' | 'wellness'
    entity_external_id TEXT NOT NULL,
    fetch_time      TEXT NOT NULL,        -- ISO 8601
    payload_json    TEXT NOT NULL         -- provider JSON
);

CREATE TABLE sync_runs (
    id              INTEGER PRIMARY KEY,
    started_at      TEXT NOT NULL,        -- ISO 8601
    completed_at    TEXT,
    status          TEXT NOT NULL CHECK(status IN ('started', 'succeeded', 'failed', 'partial-failure')),
    error_summary   TEXT
);

CREATE TABLE sync_cursors (
    id              INTEGER PRIMARY KEY,
    dataset         TEXT NOT NULL UNIQUE CHECK(dataset IN ('activities', 'wellness')),
    last_cursor_value TEXT NOT NULL,
    last_synced_at  TEXT                  -- ISO 8601
);
```

### 10.2 Indexes

```sql
CREATE INDEX idx_activities_start_time ON activities(start_time);
CREATE INDEX idx_activities_type ON activities(type);
CREATE INDEX idx_activity_streams_activity ON activity_streams(activity_id);
CREATE INDEX idx_activity_streams_type ON activity_streams(type);
CREATE INDEX idx_wellness_date ON daily_wellness(date);
CREATE INDEX idx_raw_payload_lookup ON raw_payloads(entity_type, entity_external_id);
```

**Decision:** Index `start_time` and `date` for range queries. Index `activity_streams(activity_id)` for activity-detail joins. Index `activity_streams(type)` to filter runs-only stream queries efficiently.

---

## 11. Configuration

| Setting | Source | Default |
|---------|--------|---------|
| `INTERVALS_API_KEY` | Environment variable | (required) |
| `INTERVALS_API_BASE_URL` | Environment variable | `https://api.intervals.icu` |
| `PACEBASE_TIMEZONE` | Environment variable | `UTC` |
| `PACEBASE_DATABASE_PATH` | Environment variable | `./pacebase.db` |
| `PACEBASE_LOG_LEVEL` | Environment variable | `INFO` |

`.env` file is optional and gitignored. Secrets are never committed or logged.

---

## 12. Testing Strategy

### 12.1 Unit Tests

- Normalization transforms (provider JSON → domain entities).
- Identity and version upsert logic.
- Metrics calculations (baselines, deviations, trends).
- Error handling (invalid records, retry rules, secret redaction).

### 12.2 Integration Tests

- SQLite migrations (schema versioning).
- Full sync with fixture data.
- MCP contract validation (schema_version, nullable fields, input validation).

### 12.3 Fixtures

| Fixture | Covers |
|---------|--------|
| `missing_wellness` | Null fields in wellness records, insufficient-data analytics. |
| `revised_activity` | Idempotent upsert on provider modification. |
| `retry_failure` | Network/429/5xx bounded retry behavior. |
| `run_streams` | Detailed stream retention for runs only. |
| `timezone_boundary` | Daily boundary crossing in athlete timezone. |

### 12.4 Acceptance Proofs

1. Bootstrap produces raw + normalized data.
2. Activity revision produces no duplicates.
3. Re-running sync is idempotent.
4. Failed sync does not advance checkpoint.
5. MCP returns structured results with all required fields.
6. 10,000-activity read completes under 1 second.

### 12.5 Constraints

- No live API calls.
- No external scheduler dependency.
- No wall-clock-dependent tests.

---

## 13. Decisions and Rationale

| Decision | Rationale |
|----------|-----------|
| Ports-and-adapters monolith | Enforces clean dependency direction without pipeline complexity or queue overhead at MVP scale. |
| Read-time analytics, no materialized tables | Simpler code, single source of truth, sufficient performance with indexed SQLite at 10k activity scale. |
| Raw payload storage | Enables reproducible calculations and future normalization improvements without re-fetching from provider. |
| Idempotent upsert by `(source, external_id)` | Handles retries and revisions cleanly; no deduplication post-hoc needed. |
| Streams only for runs | Runs are the primary analytics target; other sports' summary fields are sufficient for MVP MCP tools. |
| MCP stdio only | Matches AI agent consumption patterns; no HTTP server needed at MVP. |
| NULL for missing metrics | Prevents statistical contamination of baselines; zero ≠ unmeasured. |
| No Hermes in this repo | Pacebase is vendor-neutral. Hermes (or any agent) consumes MCP like any other client. |

---

## 14. Out of Scope

The following are explicitly out of scope for the MVP:

- Additional data sources (Strava, Garmin direct, FIT imports, etc.).
- Goals, training plans, subjective feedback.
- Remote HTTP endpoints, authentication, REST, GraphQL, web UI, SDK.
- Medical advice, injury prediction, health verdicts.
- Hermes-specific code. Hermes is an out-of-scope consumer that interacts with Pacebase exclusively through the MCP interface.

---

*End of specification.*
