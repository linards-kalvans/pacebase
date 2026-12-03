# Activity Categories Design

**Date:** 2026-08-24
**Status:** Approved design; implementation complete

> **Superseded operational guidance:** The destructive reimport procedure in
> this historical design is no longer recommended. Use the in-place range
> reimport and validated backup procedure in the [current Phase 1 contracts](../../coaching-v2-phase-1-contracts.md#migrations-and-rollback).
> The original design is retained below for historical context.

## Problem

Intervals.icu uses a provider-specific vocabulary of raw `activity_type` values (e.g. `run`, `trailrun`, `treadmill`, `ride`, `gravelride`, `weighttraining`). Consumers that need sport-level grouping — for example, "show all my running this week" or "give me cycling volume" — must enumerate every provider type themselves. This couples consumer logic to provider details and makes cross-sport analytics fragile.

## Scope

### In scope

- Define six canonical sport categories derived from the raw provider `activity_type` at query time.
- Expose `category` as a read-time derived field on every activity response.
- Add optional `category` and `sport` filters to `get_recent_activities`.
- Upgrade `get_training_summary` to schema 2.0 with per-category breakdowns.
- Update `get_activity` to return `category` alongside `activity_type`.
- Ensure readiness and session-load tools treat `trailrun` as part of the running category.
- Document the destructive reimport procedure for full historical correction.

### Out of scope

- Database migrations or new columns. Category is computed at read time only.
- Automatic backfill or reclassification of historical data.
- Provider-specific type normalization beyond the approved mapping.
- New MCP tools. Existing tool signatures are extended in-place.
- Consumer-facing category configuration or customization.

## Design Decisions

### Read-time derivation, no persistence

Category is computed from `activity_type` via a pure classifier function at query time. No database column, migration, or stored field is added. This avoids schema churn and keeps the raw provider type as the single source of truth.

### Six approved categories

| Category | Raw provider types |
|---|---|
| `running` | `run`, `trailrun`, `treadmill` |
| `cycling` | `ride`, `gravelride`, `mountainbike`, `virtualride` |
| `swimming` | `swim`, `poolswim`, `openwaterswim` |
| `strength` | `weighttraining`, `strengthtraining` |
| `walking_hiking` | `walk`, `hike` |
| `other` | `None`, blank, unmapped, raw sentinel `"unknown"` |

The classifier normalizes by stripping whitespace and lowercasing before matching. Unknown or missing types map to `"other"`. A raw provider sentinel `"unknown"` is also classified as `"other"`, not as a distinct category.

### `sport` vs `category` parameters (get_recent_activities only)

`get_recent_activities` distinguishes between:

- `sport` — exact raw provider `activity_type` filter (e.g. `"run"` only, excludes `trailrun`). Applied at the repository layer.
- `category` — derived sport category filter (e.g. `"running"` includes `run`, `trailrun`, `treadmill`). Applied in-memory after the repository fetch.

Both filters intersect with AND semantics. The training summary has no `sport` or `category` filter parameters.

### Training summary schema 2.0

`get_training_summary` moves from schema 1.0 to 2.0. The new response shape uses trailing 7-day and 28-day windows anchored on the athlete's configured timezone. Each window contains:

- `all_activity_count` — total activities in the window across all categories.
- `all_training_load` — sum of training load across all categories (nullable).
- `all_training_load_sample_count` — number of activities that reported training load (integer).
- `by_category` — exactly six entries (one per approved category), each with:
  - `activity_count`
  - `distance_m` (nullable)
  - `duration_s` (nullable)
  - `elevation_gain_m` (nullable)
  - `training_load` (nullable)
  - `training_load_sample_count`

There is no mixed-sport distance/duration/elevation total. Consumers must sum across categories if they need a cross-sport aggregate.

### Readiness and session-load tools

`get_training_readiness`, `get_trail_race_readiness`, and `assess_session_load` use schema version `1.2`. Their running-category logic includes `trailrun` (the classifier treats it as running). Comparables in `assess_session_load` remain exact raw type matches — the classifier does not affect comparability, only category aggregation.

### Retained streams

Retained HR/pace streams (accessible via `include_streams` on `get_activity`) apply to running-category activities (road and trail runs). This is a change from the MVP, which limited streams to exact raw `run` type only.

## API Contracts

### `get_recent_activities`

**Schema version:** 1.1

**Parameters:**

| Parameter | Required | Type | Description |
|---|---|---|---|
| `days` | yes | int | Trailing window size, 1–3650 |
| `sport` | no | string \| null | Exact raw `activity_type` filter (repository-level) |
| `category` | no | string \| null | Derived category filter (in-memory, AND with `sport`) |

**Response fields:**

- `schema_version`: `"1.1"`
- `period_days`: requested window
- `sport`: echoed filter value
- `category`: echoed filter value
- `activities[]`: each activity carries `activity_type` (raw) and `category` (derived)

### `get_activity`

**Schema version:** 1.1

Each activity payload carries both `activity_type` and `category`. Streams are retained for running activities only.

### `get_training_summary`

**Schema version:** 2.0

**Parameters:**

| Parameter | Required | Type | Description |
|---|---|---|---|
| `start` | yes | string (ISO date) | Start of date range |
| `end` | yes | string (ISO date) | End of date range |

**Response structure:**

```json
{
  "schema_version": "2.0",
  "start": "YYYY-MM-DD",
  "end": "YYYY-MM-DD",
  "volume": {
    "method": "category_aggregate_distance_duration_elevation_load",
    "days_7": {
      "all_activity_count": 5,
      "all_training_load": 42.5,
      "all_training_load_sample_count": 4,
      "by_category": {
        "running": {
          "activity_count": 3,
          "distance_m": 25000,
          "duration_s": 7200,
          "elevation_gain_m": 300,
          "training_load": 30.0,
          "training_load_sample_count": 3
        },
        "cycling": {
          "activity_count": 1,
          "distance_m": 15000,
          "duration_s": 3600,
          "elevation_gain_m": 200,
          "training_load": 10.0,
          "training_load_sample_count": 1
        },
        "swimming": {
          "activity_count": 0,
          "distance_m": null,
          "duration_s": null,
          "elevation_gain_m": null,
          "training_load": null,
          "training_load_sample_count": 0
        },
        "strength": {
          "activity_count": 1,
          "distance_m": null,
          "duration_s": 2400,
          "elevation_gain_m": null,
          "training_load": 2.5,
          "training_load_sample_count": 1
        },
        "walking_hiking": {
          "activity_count": 0,
          "distance_m": null,
          "duration_s": null,
          "elevation_gain_m": null,
          "training_load": null,
          "training_load_sample_count": 0
        },
        "other": {
          "activity_count": 0,
          "distance_m": null,
          "duration_s": null,
          "elevation_gain_m": null,
          "training_load": null,
          "training_load_sample_count": 0
        }
      }
    },
    "days_28": {
      "all_activity_count": 18,
      "all_training_load": 120.0,
      "all_training_load_sample_count": 12,
      "by_category": { ... same six categories ... }
    }
  }
}
```

Numeric metrics are `null` when no in-window activity of that category reported the value. They never default to zero. `by_category` always contains exactly six entries in canonical order.

### `get_training_readiness`, `get_trail_race_readiness`, `assess_session_load`

**Schema version:** 1.2 (unchanged)

Running behavior includes `trailrun`. Comparables remain exact raw type matches.

## Data and Reimport Behavior

### No automatic backfill

Category classification is applied at read time. When the classifier mapping changes (new raw type added, or type reassigned), the new mapping applies immediately to all existing data on the next query. No database migration is needed because no column stores category.

### Full historical correction (operator-led)

When raw `activity_type` values in the normalized store need correction (e.g. a provider changed its type vocabulary, or historical data was misclassified at ingestion time), the operator performs a destructive reimport:

1. **Stop the sync timer.** Disable the systemd timer or external scheduler.
2. **Remove the database files.** Delete the configured SQLite database, its `-wal` file, and its `-shm` file. This is destructive — all normalized data is lost.
3. **Run a full sync.** Execute `uv run pacebase sync` from the checkout root. The sync re-fetches all data from the provider within the configured bootstrap window and re-normalizes it.
4. **Restart the timer.** Re-enable the systemd timer or external scheduler.

Source provider data remains the origin of truth. The reimport does not modify the provider; it re-downloads and re-normalizes from the provider into the local store.

### Data safety

- Raw provider JSON is retained immutably with fetch time and cursor provenance.
- Identities are `(source, external_id)`. Re-running sync is idempotent.
- Missing provider metrics remain `null`. They never default to zero.
- Sync cursors advance only after successful page persistence.

## Test and Acceptance Criteria

- Category classifier returns correct mapping for every approved raw type and for `None`, blank, and unknown inputs.
- `get_recent_activities` with `category="running"` returns `run`, `trailrun`, and `treadmill` activities; excludes `ride`, `swim`, `weighttraining`.
- `get_recent_activities` with `sport="run"` returns only `run` activities; excludes `trailrun` and `treadmill`.
- `get_recent_activities` with both `sport` and `category` filters intersects results.
- `get_recent_activities` with an invalid category raises `ValueError` before any repository call.
- `get_activity` response includes both `activity_type` and `category` for every activity.
- `get_training_summary` returns schema 2.0 with exactly six `by_category` entries in canonical order.
- `get_training_summary` reports `null` for metrics with no contributing samples; never reports `0` for a missing metric.
- `get_training_summary` does not return a mixed-sport distance/duration/elevation total.
- `get_training_readiness` and `assess_session_load` treat `trailrun` as part of running.
- `assess_session_load` comparables use exact raw type, not category.
- Retained streams are only available for running-category activities.
- Performance: MCP reads return under one second against 10,000 activities.
- All tests remain offline and deterministic; no live Intervals requests.

## Non-Goals

- No database schema changes or migrations.
- No automatic backfill or reclassification of historical data.
- No consumer-configurable category mappings.
- No new MCP tools.
- No provider-specific normalization beyond the approved mapping.
- No cross-sport aggregate totals in training summary.
