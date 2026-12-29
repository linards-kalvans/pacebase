# Coaching v2 Phase 1: implemented contracts

This document describes the current implementation, not the proposed signatures in the [foundations specification](proposals/coaching-v2/01-foundations.md). Pacebase exposes local stdio MCP; sync and reimport contact the configured provider. See the [Garmin MCP contract](../README.md#garmin-measurements) for schema 3.0 fields. Logical coaching-only export/import is not implemented. The CLI wires 15 read tools, 43 planning/state tools, four activity-feedback tools, four matching/link tools, three additional composition tools, and eleven Phase 3 performance/race/result/progress tools: 80 total. With all optional services omitted, `create_server` registers only the 15 reads. See the [Phase 2 contracts](coaching-v2-phase-2-contracts.md) for implemented planning.

Signatures below use Python-like notation for MCP JSON arguments: `str` dates are ISO `YYYY-MM-DD`; `None` means JSON null. Defaults are shown explicitly. Times are athlete-local calendar dates in `PACEBASE_TIMEZONE`, including DST. Nullable arguments without defaults are still required. Responses are versioned per tool, not by a global API version; deletion acknowledgements omit `schema_version`.

## Phase 1A: evidence and quality

```python
get_recovery_quality(target_date: str | None = None)
get_data_quality(as_of: str | None = None)
get_trail_race_evidence(race_date: str, distance_m: float, elevation_gain_m: float)
```

Recovery quality returns schema `1.0`, `as_of`, `timezone`, method and `hrv`, `resting_hr`, `sleep`. Each has value, unit (ms, bpm, hours respectively), observation date and age, freshness, type information, baseline, deviation, reasons and optional reference. The inclusive assessment window is `[target_date - 27 days, target_date]`. Each metric selects its latest non-null observation; its baseline uses earlier non-null observations within that window. Baseline dates are the first and last actual baseline observations, not the nominal window bounds. `sufficient` requires at least 14 baseline samples; a mean and deviation may still be returned with fewer. Missing data remains null. Freshness is `fresh` at age 0, `delayed` at age 1, `stale` thereafter, or `missing`. Reasons include `no_observations`, `no_baseline`, `insufficient_baseline` and `hrv_type_unknown`.

Intervals `hrvSDNN` and `hrv_sdnn` explicitly identify SDNN; generic `hrv` and pre-v3 rows have unknown type by default. The current alias takes precedence, blank aliases are absent, zero is retained, and malformed nonblank SDNN values are not relabeled by falling back to generic HRV. Operators may opt in with `PACEBASE_GENERIC_HRV_TYPE` (`rmssd` or `sdnn`, case-insensitive) to label a present generic `hrv` value only when no explicit nonblank SDNN alias exists; unset or blank remains the strict default and leaves it unknown. Unknown-type HRV is visible but has no quality baseline, deviation or reference comparison. Typed baselines use only the same type. On an upsert, an incoming null type preserves the stored type while an incoming non-null type replaces it; consequently, a changed generic measurement can inherit an earlier label and be mislabeled if provider provenance changed. Explicit profile references have `source` (`manual`, `provider`, `derived`), nonempty `unit`, `measurement_type` (`rmssd`, `sdnn`), `reference_kind` (`nightly`, `rolling_7d`), positive ordered bounds, effective date and optional description. Only the latest compatible nightly reference effective on the observation date, with matching type and unit (`ms`), is compared; status is `below`, `within` or `above`. A rolling-seven-day band is stored but not compared to a nightly observation. No reference is inferred. A source label does not mean a band was automatically imported.

`get_data_quality` separates observations bounded by `as_of` from **current** operational sync metadata. Dataset attempts have requested bounds and clean, partial, failed or interrupted outcomes; absent legacy evidence is unknown. A clean empty request is not a failure. Coverage is derived from clean completed provider requests, not inferred from last activity or sync timestamp. A clean request establishes coverage only for requested days before its athlete-local completion day; the completion day and later days are not fully observed by that attempt. Even complete provider coverage establishes only what that provider returned, not that every workout was recorded. Do not equate an empty covered interval with no training in real life.

`get_recovery_status` retains its aggregate count and flag: the maximum per-metric count includes the latest observation and determines whether it is below 14. Its HRV baseline uses the latest observation’s series. For [Garmin overnight HRV](garmin-api-coverage.md), this is `garmin_overnight_average`. Use recovery quality for per-metric sufficiency. `get_trail_race_readiness` retains deprecated probability-named heuristic bounds, which are not finish probabilities. Use the evidence-only tool for new clients; both require a race 1–62 local days ahead and report evidence rather than medical advice or prescription.

The legacy pace-versus-heart-rate efficiency slope pools qualifying runs without controlling for terrain, intensity, duration or workout type. It is not a fitness trend or evidence of a change in fitness. When all qualifying runs have the same average heart rate, the legacy calculation returns a zero slope even though the slope is not identifiable. This compatibility behavior remains unchanged; do not interpret that zero as a measured relationship.

Use `get_recovery_quality` and the context's `recovery_quality` as authoritative for HRV qualification; do not use the legacy recovery baseline to bypass unknown provenance. A sanitized local provenance outcome remains unknown, so no measurement type or reference range should be inferred. See the [follow-up report](coaching-v2-follow-up-report.md).

## Phase 1B: training history

```python
get_period_training_summary(start: str, end: str)
get_rolling_training_summary(as_of: str | None = None, windows: list[int] | None = None)
get_training_history(start: str, end: str, group_by: str = "calendar_week")
get_athlete_summary(as_of: str | None = None, lookback_days: int = 365)
```

Exact and history intervals are inclusive and limited to 3,650 days. Rolling windows default to `[7, 28]`; supply 1–10 distinct window lengths, each 1–3,650 days. Lookback is 1–3,650 days. `group_by` is `calendar_week` or `calendar_month`. Omitted `as_of` means the current athlete-local day. Weeks are Monday–Sunday; boundary buckets identify both calendar bounds and included bounds, and `is_partial`. Each period reports `coverage_status` (`complete`, `partial`, `uncovered`), `covered_days`, `total_days`, and `is_complete`.

Category totals separate running, cycling, swimming, strength, walking/hiking and other. They include observed counts and active days, distance and ascent in metres, duration in seconds, load and its sample count, and maximum session metrics. Totals sum available observations and can therefore be incomplete when individual fields are absent. An empty category in a clean fully covered provider interval has zero totals; without coverage, observed counts can be zero while unavailable totals are null. Complete coverage does not prove complete real-world training or complete metric reporting.

Athlete summaries calculate weekly mean and median using complete covered calendar weeks only, including covered zero weeks. The sustained four-week running figure is the largest **total** over four consecutive complete covered weeks, not a weekly mean or the four best separate weeks. Longest-run 90/365-day windows require complete provider coverage and must fit within the requested lookback. Missing metrics stay null. `get_training_summary(start, end)` clips its nominal 7- and 28-day windows to the requested range; it is not a substitute for a full rolling read.

Example MCP tool calls (arguments are JSON):

```json
{"name":"get_rolling_training_summary","arguments":{"as_of":"2026-08-16","windows":[7,28]}}
{"name":"get_training_history","arguments":{"start":"2026-08-01","end":"2026-08-31","group_by":"calendar_week"}}
```

The first requests two full windows ending August 16; the second includes clipped first and last weeks. Inspect each period's coverage before interpreting totals.

## Phase 1C: locally authored state

```python
get_athlete_profile()
update_athlete_profile(patch: dict[str, object], expected_version: int | None = None)
set_training_constraint(constraint_type: str, start_date: str, end_date: str, scope: str | None = None, notes: str | None = None)
list_training_constraints(as_of: str | None = None, include_archived: bool = False, limit: int = 50, offset: int = 0)
update_training_constraint(constraint_id: int, patch: dict[str, object], expected_version: int | None = None)
archive_training_constraint(constraint_id: int, expected_version: int | None = None)
create_goal_v2(event: str, goal_type: str = "race", target_date: str | None = None, distance_m: float | None = None, ascent_m: float | None = None, status: str = "active", gpx_xml: str | None = None, priority: str | None = None, effective_start: str | None = None, notes: str | None = None, category: str | None = None, terrain: str | None = None, target_time_s: int | None = None, completion_objective: str | None = None, event_url: str | None = None, metric: str | None = None, unit: str | None = None, period: str | None = None, target_min: float | None = None, target_max: float | None = None)
update_goal_v2(goal_id: int, patch: dict[str, object])
get_goal_v2(goal_id: int, include_route: bool = False)
list_goals_v2(status: str | None = None, goal_type: str | None = None, limit: int = 50, offset: int = 0)
get_goal_progress(goal_id: int, as_of: str | None = None, period_start: str | None = None)
record_subjective_feeling_v2(energy: int | None = None, sleep_quality: int | None = None, soreness: int | None = None, stress: int | None = None, motivation: int | None = None, note: str | None = None, timestamp: str | None = None, idempotency_key: str | None = None)
update_subjective_feeling_v2(feeling_id: int, patch: dict[str, object])
```

Profile starts empty at version 0. Patch fields are `primary_sport`, `secondary_sports`, `terrain_preferences`, `preferred_long_run_days`, `available_days`, `availability`, `strength_equipment`, `coaching_preferences`, `zones` and `hrv_references`. Omitted fields remain unchanged; explicit null clears optional values or collections. Collection patches replace the collection. Weekdays use English weekday names; availability durations are positive integer seconds and minimum cannot exceed maximum. Zone bounds are ordered; heart-rate and pace bounds must be positive, intensity bounds nonnegative. Configured timezone remains authoritative. Expected versions reject stale profile and constraint writes. Constraints use inclusive dates, types `travel`, `time`, `load_restriction`, `other`, and are archived rather than deleted. List pagination is 1–100 with nonnegative offset.

Typed goals retain the legacy goal identity and links. Types are `race`, `volume`, `consistency`, `performance`; priority is `A`, `B` or `C`. Metrics are `run_distance` and `run_elevation_gain` (m), `run_duration` (s), and `run_session_count` and `strength_session_count` (count). Periods are `calendar_week`, `calendar_month`, `once`; metric/unit and metric/category combinations are validated. Volume and consistency goals require a metric, period and at least one target bound; `once` also requires `effective_start`. Targets are finite, nonnegative and ordered; count targets must be whole numbers (`3.0` remains accepted for legacy rows). Typed dates must be calendar dates and `target_date` cannot precede `effective_start`. Race goals require `target_date`; distance and ascent are nonnegative when supplied, and `target_time_s` is a positive integer. Performance goals add an explicit whole-activity benchmark: a positive `distance_m`, an explicit `category`, a positive `target_time_s` and a `period` (`once` also requires `effective_start`). GPX overrides distance/ascent and is limited to 25 MiB; a zero-length GPX does not erase the supplied/existing distance on typed non-race writes, while legacy race behavior is unchanged.

Progress is deterministic and depends on provider coverage; it never declares an open or uncovered period failed. A period before `effective_start` reports `not_started`, distinct from `after_deadline`. A count metric with an empty observed count outside complete coverage stays null rather than becoming a proven zero. Performance progress compares only whole recorded activities with the exact benchmark `distance_m` and matching `category`, taking the fastest recorded `duration` in seconds; there is no segment, personal-best or guessed tolerance. A comparable observed result is reported even when coverage or the window is incomplete, but `target_met` requires a complete window with complete coverage. With no comparable fully recorded activity, `actual` is null and the reason includes `no_comparable_benchmark_activity`. Legacy goal reads omit typed fields; legacy updates preserve typed details, but clients must use v2 to inspect them. Rows saved by earlier versions remain readable even when optional text is blank or a performance row predates the benchmark fields; such rows return `not_measurable` progress with a reason until completed.

Feedback ratings are optional integers 1–5, with at least one rating or nonblank note. Higher energy, sleep quality and motivation mean more/better; higher soreness and stress mean more/worse. Timestamps must be timezone-aware; omission uses athlete-local now. Explicit-null patches clear ratings or notes, but not timestamps or the last observation. Idempotency keys return the original result for the same canonical request, conflict on a different request, and remain reserved after deletion. Legacy writes still require all five ratings; legacy reads may return null ratings for v2-created partial rows.

Goal and feeling updates apply their validated changes to the latest row in a single write transaction. Disjoint patches therefore preserve each other; a goal deleted before the update cannot be resurrected, and a feeling deleted before the update cannot be changed. Goal and feeling patch signatures do not accept an expected version. Profile and constraint writes instead use version checks: when `expected_version` is omitted, the version read by the service is still checked at commit, so a concurrent write can conflict and must be retried after re-reading. An archived constraint cannot be updated.

Examples (illustrative, not athlete recommendations):

```json
{"name":"create_goal_v2","arguments":{"event":"Weekly volume","goal_type":"volume","category":"running","metric":"run_distance","unit":"m","period":"calendar_week","target_min":35000,"target_max":45000}}
{"name":"get_goal_progress","arguments":{"goal_id":1,"as_of":"2026-08-12"}}
{"name":"update_athlete_profile","arguments":{"patch":{"available_days":["monday","thursday"]},"expected_version":0}}
{"name":"record_subjective_feeling_v2","arguments":{"energy":3,"note":"Example observation","idempotency_key":"example-001"}}
```

IDs and expected versions must come from the actual local database. A midweek progress response reports actual-to-date and remaining days, with `target_met: null` until an eligible period is complete.

## Migrations and rollback

Startup applies pending migrations through SQLite `user_version` 12, one atomic transaction per version. From v2: v3 adds HRV provenance and per-dataset attempt metadata without inventing legacy evidence; v4 creates an empty profile, zones, references and constraints; v5 rebuilds goals and links while copying IDs, GPX and timestamps and classifies legacy goals as races; v6 rebuilds feelings with nullable ratings and adds the retry ledger while preserving existing rows. Versions 7–10 are described in the [Phase 2 migration notes](coaching-v2-phase-2-contracts.md#retention-migration-and-compatibility). Schema v11 converges `dataset_sync_attempts` on `error_reason`: a legacy `error_summary` column is renamed with stored values preserved, an existing `error_reason` column is untouched, and an ambiguous column shape fails startup without changing the schema or version. Schema v12 adds an empty `race_results` table for explicit race-result linkage; existing goals, plans, revisions and activities are unchanged and no result is invented. Each successful step commits separately: failure in a later step leaves earlier steps applied. There is no down migration.

Before opening a production database with the new version, take a private SQLite backup API snapshot and validate `PRAGMA integrity_check` and `PRAGMA foreign_key_check`. The [README backup procedure](../README.md#sqlite-backup-restore-and-reimport) includes commands. Restore into an isolated copy and verify goals, GPX, plans, links and feelings before switching. For rollback, stop all writers, restore a verified pre-upgrade snapshot to a new path and run the previous application version against it. Preserve the current database and WAL/SHM sidecars for recovery; post-snapshot changes are not in the restored backup. Protect snapshots as sensitive personal data.

`pacebase reimport --start YYYY-MM-DD --end YYYY-MM-DD` refreshes an inclusive historical range in place; end cannot exceed athlete-local today. It appends raw records and upserts source identities without touching scheduled cursors or terminal-completion watermarks. It is not a mirror: missing provider records are not deleted, and a failed or partial operation can leave already persisted pages. Local coaching state is not reconstructed by a fresh source import. Full-database backup/restore is available; selective logical export/import remains deferred.

Performance tests exist for selected service reads, including 3,650-day history and athlete summary on 10,000 seeded activities, with a one-second threshold. They do not measure every MCP tool or goal-progress path; no blanket performance result is asserted here.
