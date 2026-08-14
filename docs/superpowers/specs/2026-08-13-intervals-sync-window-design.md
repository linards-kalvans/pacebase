# Intervals Sync — Date Window Design Specification

**Date:** 2026-08-13
**Status:** Design approved
**Scope:** Implementation-ready specification for the Intervals.icu 422 fix and date-window sync model.

---

## 1. Goal

Make `pacebase sync` successfully fetch activities and wellness from Intervals.icu by supplying the `oldest` and `newest` local ISO date query parameters that the Intervals.icu API requires. Replace the broken cursor-driven full-fetch model with a deterministic date-window model that supports both historical bootstrap and incremental overlap-safe re-fetch.

---

## 2. Problem / Root Cause

### 2.1 Observed failure

`pacebase sync` fails with HTTP 422 from the Intervals.icu API when fetching `/athlete/{id}/activities` and `/athlete/{id}/wellness`.

### 2.2 Root cause

The Intervals.icu activity and wellness list endpoints require `oldest` and `newest` query parameters formatted as local ISO dates (`YYYY-MM-DD`). The current `IntervalsAdapter.activity_pages()` and `wellness_pages()` methods construct HTTP GET requests with **no** date-range query parameters. The API rejects the request as malformed, returning 422 before any data is returned.

Additionally, the current adapter signature receives a provider cursor string and passes it as part of the pagination chain. The Intervals.icu API does not use a cursor-based pagination model for these endpoints — it uses date-range filtering. The cursor abstraction is a mismatch with the provider's actual API contract.

---

## 3. Requirements

### 3.1 Settings

| # | Setting | Type | Required | Default |
|---|---------|------|----------|---------|
| 1 | `PACEBASE_BOOTSTRAP_OLDEST` | `YYYY-MM-DD` string | No | Athlete-local today minus 10 calendar years |
| 2 | `PACEBASE_TIMEZONE` | IANA timezone | Yes | `UTC` |

- `PACEBASE_BOOTSTRAP_OLDEST` is validated **before** any HTTP call. Invalid format or future date raises `ConfigurationError` with a clear message.
- The setting is optional. When absent, the planner derives bootstrap oldest as athlete-local today minus 10 calendar years.
- Never log the API key or the computed date range.

### 3.2 DateWindowPlanner

A pure application-layer module with **no** HTTP or SQLite imports.

**Inputs:**
- `today: date` — athlete-local calendar date (derived from `datetime.now(athlete_timezone).date()`).
- `timezone: ZoneInfo` — athlete configured timezone.
- `bootstrap_oldest: date | None` — from settings or derived.
- `most_recent_terminal_completed_at: datetime | None` — timestamp of the most recent terminal (succeeded or partial-failure) sync run, or `None` if no prior run exists.

**Outputs:**
- `DateWindow(oldest: date, newest: date)` — validated date range for the sync request.

**Bootstrap mode** (no prior terminal run):
```
oldest = bootstrap_oldest (settings or today - 10 years)
newest = today
```

**Incremental mode** (prior terminal run exists):
```
baseline = most_recent_terminal_completed_at converted to athlete-local date
oldest = baseline - 7 calendar days
newest = today
```

The 7-day overlap buffer ensures that provider revisions to older records are captured during the re-fetch window. Existing idempotent upserts handle duplicate records deterministically.

### 3.3 SyncService

- Reads the most recent terminal sync run (`succeeded` or `partial-failure`) through the `SyncStateReader` repository protocol.
- Plans **one shared date window** using `DateWindowPlanner`.
- Passes the same window to both activity and wellness adapter page methods.
- `sync_cursor` remains a page-persistence checkpoint only. The cursor is saved after each page is persisted but is **not** stored as a fake `page-complete` provider cursor value.
- The date window, not the cursor, drives the API request parameters.

### 3.4 SourceAdapter Protocol

Update the protocol to accept a date window instead of a cursor:

```python
class SourceAdapter(Protocol):
    @property
    def capabilities(self) -> set[str]: ...

    def activity_pages(
        self,
        window: DateWindow,
    ) -> AsyncIterator[Page[Mapping[str, Any]]]: ...

    def wellness_pages(
        self,
        window: DateWindow,
    ) -> AsyncIterator[Page[Mapping[str, Any]]]: ...

    async def run_streams(
        self,
        external_id: str,
    ) -> RunStreams | None: ...
```

### 3.5 IntervalsAdapter

- `activity_pages()` and `wellness_pages()` receive a `DateWindow`.
- Serializes `?oldest={YYYY-MM-DD}&newest={YYYY-MM-DD}` as query parameters on the HTTP GET request.
- Uses the athlete's local timezone to derive the `YYYY-MM-DD` strings (never UTC).
- The Intervals.icu API returns all records within the date range in a single page. No cursor pagination is needed for these endpoints.
- `run_streams()` is unchanged — it fetches streams for a single activity by external ID.

### 3.6 Failure and Recovery

| Scenario | Behavior |
|----------|----------|
| Provider-wide failure (auth, transport, config) | Do **not** advance any window. Run ends as `failed`. Next sync reuses the same window. |
| Partial failure (bad items) | Run ends as `partial-failure`. This is a terminal run. Next sync advances the baseline window using this run's `completed_at`. |
| Successful fetch | Run ends as `succeeded`. Next sync advances the baseline window. |

The 7-day overlap buffer means partial failures naturally re-fetch overlapping records on the next run, which are idempotently upserted.

---

## 4. Flow Diagram

```
┌──────────────┐
│ External     │
│ Scheduler    │
│ (cron/… )    │
└──────┬───────┘
       │
       ▼
┌─────────────────────────────────────────────────────────┐
│  SyncService.sync()                                     │
│                                                         │
│  1. Read most recent terminal sync run (succeeded or    │
│     partial-failure) via repository protocol            │
│                                                         │
│  2. DateWindowPlanner(today, timezone,                  │
│     bootstrap_oldest, most_recent_terminal_completed_at)│
│     → DateWindow(oldest, newest)                        │
│                                                         │
│  3. IntervalsAdapter.activity_pages(window)            │
│     GET /athlete/{id}/activities?oldest=...&newest=... │
│     → yield Page(items, next_cursor=None)              │
│                                                         │
│  4. IntervalsAdapter.wellness_pages(window)            │
│     GET /athlete/{id}/wellness?oldest=...&newest=...   │
│     → yield Page(items, next_cursor=None)              │
│                                                         │
│  5. Persist raw payloads, normalize, upsert            │
│     (idempotent by source+external_id)                 │
│                                                         │
│  6. Finish sync run with status                        │
│     (succeeded / failed / partial-failure)             │
└─────────────────────────────────────────────────────────┘
```

---

## 5. Contracts

### 5.1 DateWindowPlanner API

```python
@dataclass(frozen=True, kw_only=True)
class DateWindow:
    oldest: date
    newest: date


class DateWindowPlanner:
    """Pure function: inputs → validated date range.

    No HTTP, no SQLite, no framework imports.
    """

    def __init__(
        self,
        *,
        today: date,
        timezone: ZoneInfo,
        bootstrap_oldest: date | None = None,
        most_recent_terminal_completed_at: datetime | None = None,
    ) -> None: ...

    def plan(self) -> DateWindow: ...
```

### 5.2 Settings Extension

```python
@dataclass(frozen=True, kw_only=True)
class Settings:
    intervals_api_key: str
    intervals_api_base_url: str
    database_path: Path
    timezone: ZoneInfo
    log_level: str
    bootstrap_oldest: date | None = None  # NEW
```

`load_settings()` validates `PACEBASE_BOOTSTRAP_OLDEST`:
- Must parse as `YYYY-MM-DD`.
- Must not be in the future (relative to athlete-local today).
- Raises `ConfigurationError` with a clear message on failure.
- `None` when absent from environment.

### 5.3 SourceAdapter Protocol (Updated)

```python
@runtime_checkable
class SourceAdapter(Protocol):
    @property
    def capabilities(self) -> set[str]: ...

    def activity_pages(self, window: DateWindow) -> AsyncIterator[Page[Mapping[str, Any]]]: ...

    def wellness_pages(self, window: DateWindow) -> AsyncIterator[Page[Mapping[str, Any]]]: ...

    async def run_streams(self, external_id: str) -> RunStreams | None: ...
```

### 5.4 IntervalsAdapter HTTP Contract

```
GET https://intervals.icu/api/v1/athlete/{id}/activities?oldest=YYYY-MM-DD&newest=YYYY-MM-DD
GET https://intervals.icu/api/v1/athlete/{id}/wellness?oldest=YYYY-MM-DD&newest=YYYY-MM-DD
```

- `oldest` and `newest` are the athlete's local calendar dates.
- No cursor parameter.
- Response is a JSON array of records within the inclusive date range.
- `next_cursor` is always `None` (single-page response).

### 5.5 SyncService Contract

```python
class SyncService:
    async def sync(self) -> SyncOutcome:
        """Run one full sync over activities and wellness.

        1. Read most recent terminal (succeeded/partial-failure)
           sync run via repository protocol.
        2. Plan one shared date window.
        3. Fetch activities and wellness using the window.
        4. Persist, normalize, upsert.
        5. Finish run.
        """
```

---

## 6. Errors and Data Correctness

### 6.1 Configuration Errors

| Error | Condition | Message |
|-------|-----------|---------|
| `ConfigurationError` | `PACEBASE_BOOTSTRAP_OLDEST` not parseable as `YYYY-MM-DD` | "PACEBASE_BOOTSTRAP_OLDEST is not a valid date (expected YYYY-MM-DD): '{value}'" |
| `ConfigurationError` | `PACEBASE_BOOTSTRAP_OLDEST` is in the future | "PACEBASE_BOOTSTRAP_OLDEST ({date}) is in the future; must be today or earlier" |

These are raised during `load_settings()`, before any HTTP call or sync attempt.

### 6.2 Data Correctness Rules

- **Idempotency:** Identity is `(source, external_id)`. Re-running a sync with the same window produces identical database state.
- **Overlap safety:** The 7-day overlap buffer means partial failures naturally re-fetch overlapping records on the next run. Idempotent upserts handle duplicates.
- **NULL semantics:** Missing provider metrics remain `NULL`/optional. Never default to zero.
- **Timezone:** All date window parameters use the athlete's configured IANA timezone. Source timestamps are retained as-is.
- **Raw payload immutability:** Original provider JSON is stored once per fetch with provenance. Never modified.
- **Cursor semantics:** `sync_cursor` is a page-persistence checkpoint only. No fake `page-complete` provider cursor is stored. The date window, not the cursor, drives API requests.
- **Failure preservation:** Provider-wide failures do not advance the terminal baseline window. The next sync reuses the same window.

---

## 7. Testing

### 7.1 Settings Validation

| Test | Input | Expected |
|------|-------|----------|
| Valid bootstrap oldest | `PACEBASE_BOOTSTRAP_OLDEST=2014-01-15` | `Settings.bootstrap_oldest = date(2014, 1, 15)` |
| Invalid format | `PACEBASE_BOOTSTRAP_OLDEST=not-a-date` | `ConfigurationError` with parseable message |
| Future date | `PACEBASE_BOOTSTRAP_OLDEST=2099-12-31` | `ConfigurationError` with future-date message |
| Absent | No env var | `Settings.bootstrap_oldest = None` |
| Empty string | `PACEBASE_BOOTSTRAP_OLDEST=` | `Settings.bootstrap_oldest = None` |

### 7.2 DateWindowPlanner — Pure Function Tests

| Test | Input | Expected Output |
|------|-------|-----------------|
| Bootstrap (no prior run) | `today=2026-08-13`, `tz=UTC`, `bootstrap_oldest=None` | `oldest=2016-08-13`, `newest=2026-08-13` |
| Bootstrap (explicit oldest) | `today=2026-08-13`, `tz=UTC`, `bootstrap_oldest=2020-01-01` | `oldest=2020-01-01`, `newest=2026-08-13` |
| Incremental (prior success) | `today=2026-08-13`, `tz=UTC`, `completed_at=2026-08-12T14:00:00Z` | `oldest=2026-08-05`, `newest=2026-08-13` |
| Incremental (partial-failure) | `today=2026-08-13`, `tz=UTC`, `completed_at=2026-08-10T08:30:00Z` | `oldest=2026-08-03`, `newest=2026-08-13` |
| Timezone boundary | `today=2026-08-13`, `tz=America/New_York`, `completed_at=2026-08-12T23:00:00Z` | Baseline = `2026-08-12` (local), `oldest=2026-08-05` |
| No bootstrap oldest, 10-year offset | `today=2026-08-13`, `tz=UTC`, `bootstrap_oldest=None` | `oldest=2016-08-13` |
| Incremental with no bootstrap oldest | `today=2026-08-13`, `tz=UTC`, `completed_at=2026-08-12T14:00:00Z` | `oldest=2026-08-05`, `newest=2026-08-13` (bootstrap_oldest ignored) |

### 7.3 Adapter URL Query Contract

| Test | Input | Expected URL |
|------|-------|-------------|
| Activities page | `window=DateWindow(2026-08-05, 2026-08-13)` | `GET /athlete/123/activities?oldest=2026-08-05&newest=2026-08-13` |
| Wellness page | `window=DateWindow(2026-08-05, 2026-08-13)` | `GET /athlete/123/wellness?oldest=2026-08-05&newest=2026-08-13` |
| Single-day window | `window=DateWindow(2026-08-13, 2026-08-13)` | `GET /athlete/123/activities?oldest=2026-08-13&newest=2026-08-13` |

### 7.4 SyncService Integration

| Test | Scenario | Expected |
|------|----------|----------|
| Bootstrap sync | No prior terminal run | Planner uses bootstrap oldest; fetches full range |
| Incremental sync | Prior succeeded run | Planner uses completed_at - 7 days as oldest |
| Partial-failure recovery | Prior partial-failure run | Planner uses partial-failure completed_at - 7 days; overlap records upserted idempotently |
| Provider failure | 422 or auth error | Run ends `failed`; no window advance; prior terminal baseline preserved |
| Same window twice | Two consecutive successful runs | Second run fetches same window; all records idempotent upserts |

### 7.5 Constraints

- No live API calls.
- No external scheduler dependency.
- No wall-clock-dependent tests — all dates and times are injected.
- `DateWindowPlanner` is pure — no side effects, no I/O.

---

## 8. Out of Scope

The following are explicitly out of scope for this design and implementation:

- **Pagination changes beyond date window:** The Intervals.icu API returns single-page responses for date-range queries. Multi-page cursor pagination within a date range is not addressed.
- **Provider cursor support:** The `SyncCursor` entity and `sync_cursor` table are not extended with a provider-specific cursor field. Cursor values are replaced with date window parameters.
- **Additional providers:** This design is specific to Intervals.icu. Other providers are handled separately.
- **Schema migration:** No new database tables or columns are introduced. The existing `sync_cursors` table is effectively superseded by the date window model. No migration is needed.
- **UI changes:** No frontend or dashboard changes.
- **Scheduler changes:** `pacebase install-systemd` and the external scheduler are not modified. The 30-minute interval and no-catch-up policy remain unchanged.
- **Backfill or incremental cursor from arbitrary date:** The planner only supports bootstrap (10-year default) and incremental (7-day overlap) modes.
- **Stream fetching changes:** `run_streams()` is unchanged — it fetches streams for a single activity by external ID. The date window does not affect stream fetching.

---

*End of specification.*
