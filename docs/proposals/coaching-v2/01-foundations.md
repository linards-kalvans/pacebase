# Phase 1 — Reliable coaching foundations

Status: proposed implementation specification. Authorize this phase first. Complete 1A, 1B and 1C in order where dependencies require it; independent work may be split into reviewable changes.

## 1. Baseline and scope

The reviewed repository has `src/pacebase/domain/entities.py`, `application/query_service.py`, `application/planning_service.py`, `adapters/mcp/server.py`, SQLite `schema_v2.py`, and `analytics/{recovery,volume,efficiency,trail_readiness}.py`. Existing planning support includes race-oriented `Goal`, `TrainingPlan`, Monday-anchored `PlanWeek`, `PlanTarget` (`long_run`, `speed`, `strength`), and `SubjectiveFeeling` with five mandatory 1–5 ratings. Planning tools are conditionally registered when a planning service is supplied. Inspect the actual branch before changing anything.

This phase delivers reliable measurements, history, durable athlete configuration and goals. Do not implement the Phase 2 workout planner or Phase 3 advanced performance analytics yet.

## 2. Phase 1A — Correctness and data quality (P0)

### 2.1 Recovery calculations

Static-review findings to reproduce with tests before fixing:

- `_latest()` in `analytics/recovery.py` filters by a lower date cutoff but not an upper cutoff; historical as-of queries may include future observations. It also relies on input ordering. Verify all callers.
- `_window_values(..., exclude_latest=True)` drops the newest row rather than the newest non-null observation of each metric. If the newest row has a missing HRV, the observation used as `hrv_latest` can be included in its own baseline.
- Overall `insufficient_data` uses the maximum sample count across metrics, so good sleep coverage can mask sparse HRV coverage.
- Response lacks independent measurement dates and baseline sample counts (the existing per-metric counts are not necessarily baseline counts).

Requirements:

1. Filter observations to the requested athlete-local as-of date, inclusive, and order deterministically. Never use future observations for an historical assessment.
2. For each metric separately, select the latest non-null valid observation, then calculate its baseline from earlier observations within a documented window. Preserve the existing 28-day method initially unless evidence/tests justify a change. Explicitly document whether the window is anchored to the assessment day or measurement day; recommended default is assessment-day window, baseline strictly before the chosen measurement. Expose the actual baseline interval.
3. Return per-metric measurement date, age in days, value, units, baseline method, baseline sample count, baseline statistic, deviation, sufficiency and freshness. A missing observation or baseline is null, not zero. Return explicit reason codes for insufficient evidence.
4. Define the overall flag clearly; preserve legacy semantics for older consumers or version the change. New consumers should use independent metric-level quality rather than the legacy aggregate.
5. Verify the mapper's units, especially sleep seconds versus normalized hours and HRV measurement type; avoid mixing RMSSD and SDNN or silently converting incompatible measures. If a source does not identify HRV type, record unknown.

Illustrative additive/versioned response fragment (numbers omitted deliberately):

```yaml
as_of: YYYY-MM-DD
timezone: Europe/Riga
hrv:
  value: null
  unit: ms
  observed_date: null
  age_days: null
  baseline:
    method: mean_non_null_28d
    start_date: YYYY-MM-DD
    end_date: YYYY-MM-DD
    sample_count: 0
    mean: null
    sufficient: false
  deviation: null
  freshness: missing
  reasons: [no_observations]
```

### 2.2 Individual HRV reference bands

Move the current Hermes hardcoded reference band into optional athlete configuration. Do not seed an actual range from example values or infer a Garmin reference from a rolling mean. Store lower/upper bounds, unit, metric type if known, source (`manual`, `provider`, `derived`), effective date, and optional source description. Distinguish reference type (e.g. nightly HRV vs rolling 7-day HRV); compare only compatible metrics. A manually entered Garmin band is not the same thing as a dynamically imported Garmin band. Derived statistical bands are optional; if implemented, version/document the method and minimum coverage. A single high or low reading is not an overtraining diagnosis.

### 2.3 Data freshness and synchronization status

Add `get_data_quality(as_of=None)` (name proposed). Expose separate status for wellness, activities and, where useful, streams; include last successful sync/attempt, last observed dates, expected coverage or gaps when inferable, missing-field counts, source and warnings. Distinguish successful sync with no new workouts from a sync failure. A rest day does not mean activity data is stale. Never imply a lack of exercise merely because coverage is unknown. Use date-based wellness freshness for daily data (e.g. today/yesterday/older/missing); do not claim precise 24-hour age without timestamps. Do not report sync status that was not actually persisted. If the sync service lacks metadata, add lightweight persisted sync-run status consistent with existing sync-window semantics. Historical queries must not present future measurements as historical observations; label current operational sync metadata separately if needed.

Suggested status categories: `fresh`, `delayed`, `stale`, `missing`, `unknown`. Define thresholds in docs, with reason codes and raw age/coverage fields. Wellness freshness should account for the athlete-local day and the possibility that today's overnight measurement has not arrived yet.

### 2.4 Protect local coaching data

The reviewed README warns that a reset loses goals, plans and feelings. Before encouraging regular writes:

- Add a documented, consistent SQLite backup/restore procedure (SQLite backup API or equivalent supported snapshot, not naive copying of a live WAL database). Prefer a CLI command if compatible with current conventions; do not introduce an external scheduler. Include restore validation and warn that backup contains personal data.
- Separate rebuilding/reimporting source-derived data from resetting user-authored state. Default to preserving user-authored state; explicit destructive reset requires clear opt-in and backup guidance. Never run this operation on the user's actual database during development.
- Preserve references from coaching records to imported activity identities through reimport. Use stable source + external ID or explicitly remap/retain unmatched links; do not trust recycled row IDs.
- Add versioned export/import of locally authored state if feasible within the phase; document any remaining limitation. Export/import must be transactional and validate referential integrity; no silent overwrite. Full DB backup/restore and rebuild safety are the mandatory gate, regardless of optional logical export.
- Migration tests must start from populated existing schema, including goal-plan links, GPX, plans, targets and feelings.

### 2.5 Race heuristic contract correction

Existing trail readiness uses a non-calibrated heuristic and exposes probability bounds. Keep the existing contract for compatibility if required, but mark probability fields deprecated/non-probabilistic and document that they must not be interpreted as finish probabilities. The new contract should expose evidence score, confidence/coverage, components, limiting factors and missing data, not a success probability. Do not redesign the heuristic in this phase; Phase 3 adds race specificity. Preserve the existing horizon constraints and document them; far-future events can still be stored without calling a near-term readiness tool.

## 3. Phase 1B — Historical training context (P0/P1)

### 3.1 Explicit range and rolling semantics

`get_training_summary(start,end)` currently queries only the given date range but returns rolling 7d/28d summaries ending at `end`. A short input range can truncate the rolling 28-day figure. Reproduce in tests.

Define clear contracts without silently changing old consumers:

| Proposed tool | Semantics |
|---|---|
| `get_period_training_summary(start,end)` | Exact inclusive calendar-date interval |
| `get_rolling_training_summary(as_of,windows=[7,28])` | Full requested rolling intervals ending at as-of, independent of caller-supplied start |
| `get_training_history(start,end,group_by="calendar_week")` | Time series grouped by calendar week or month |

The exact naming may follow repository conventions. Fix or deprecate the legacy tool with an explicit compatibility strategy. For legacy outputs that intentionally remain truncated, expose coverage and do not call them full rolling windows.

Calendar weeks are Monday–Sunday in the configured athlete timezone; handle DST boundaries and first/last partial periods. Use explicit `start_date`, `end_date`, `as_of`, `is_partial`, and coverage indicators. Include empty weeks, distinguishing known zeros from unknown/incomplete source coverage. Support bounded queries or pagination and reasonable defaults. Keep sport/category separation; do not aggregate running, cycling and strength distance into a meaningless combined distance.

Per category, where data permits: activity count, active days, distance (m), duration (s), ascent (m), longest session, training load and load sample count. Strength frequency and duration are first-class. Retain the existing normalized activity category taxonomy; do not assume all running is flat road running.

### 3.2 Historical athlete summary

Add `get_athlete_summary(as_of=None, lookback_days=365)` or equivalent deterministic read model. Report actual covered interval, complete calendar weeks and coverage limitations, and per-category:

- Median and mean weekly running volume and frequency; include weeks with known zero training.
- Highest sustained four consecutive complete weeks (weekly mean or total, explicitly labeled), not four best nonconsecutive weeks.
- Longest run distance/duration/ascent over 90 and 365 days if covered; do not imply a historical maximum is a safe current target.
- Typical strength frequency/duration and weekly ascent where known.
- Recovery summaries and quality, without clinical or causal conclusions.

Keep responses compact for small local models. No raw activity streams or all historical activities in default output.

## 4. Phase 1C — Durable coaching state (P1)

### 4.1 Athlete profile and temporary constraints

A singleton athlete profile is sufficient for the current single-athlete installation. Reuse the configured timezone as the canonical source, avoiding competing timezone settings. Persist optional:

- Primary and secondary sports, terrain preferences, preferred long-run day(s).
- Available days and typical duration ranges, strength preferences and available equipment.
- Coaching preferences (e.g. conservative progression, preferred planning detail), distinct from actual goals.
- HR/pace/intensity zones and HRV reference data with source, effective dates, units and zone method; unknown is allowed. Do not estimate age-based HRmax or thresholds by default.
- Explicit temporary constraints with start/end dates, type, scope and notes (e.g. travel, time, requested load restriction). Do not infer diagnoses.

Suggested tools: `get_athlete_profile`, `update_athlete_profile(patch, expected_version?)`, `set_training_constraint`, `list_training_constraints`, `update_training_constraint`, `archive_training_constraint`. Ensure partial updates distinguish omitted fields from explicit clear/null. Validate date ranges, positive durations and enum/range values. Profile updates should not silently rewrite goals or plans. Use an empty configuration on migration, not invented athlete values.

### 4.2 Goals beyond races

Extend current race-oriented goal functionality without breaking existing goal identifiers, GPX or plan links. Choose an additive extension or typed goal details, rather than a second competing goal store. Support at least:

| Goal type | Example (illustrative) |
|---|---|
| `race` | 35 km trail event on a chosen date, finish comfortably |
| `volume` | 35–45 km running per calendar week |
| `consistency` | Three strength sessions per week |
| `performance` | A 10 km time target or defined repeatable benchmark |

Common attributes: ID, title/event, goal type, priority, status, effective start, optional target date, notes/qualitative expectation, sport/category where relevant, created/updated timestamps. Existing race fields remain valid; extend with A/B/C priority or a documented common priority representation, terrain, target time, completion objective, optional event URL and actual result link (result link may wait for Phase 3).

For measurable goals: typed metric, unit, cadence (`calendar_week`, `calendar_month`, `once`, etc.), target value or range and comparison direction. Support min-only/max-only targets where appropriate. Validate `min <= max`, units/metric compatibility, positive durations and race distances, optional deadlines for recurring goals, and race-specific required data. Preserve old `active/completed/archived` states and consider `draft/cancelled` through a migration. Do not automatically delete, complete or deprioritize goals; return conflicts transparently for the coach to resolve.

Examples (not user-confirmed goals):

```yaml
- goal_type: volume
  metric: run_distance
  unit: m
  period: calendar_week
  target_min: 35000
  target_max: 45000
  status: active
- goal_type: consistency
  metric: strength_session_count
  unit: count
  period: calendar_week
  target_min: 3
  status: active
- goal_type: race
  event: Example spring trail race
  target_date: 2027-05-15
  distance_m: 35000
  ascent_m: 1200
  priority: A
  notes: Finish comfortably
```

Expand `create_goal`, `update_goal`, `get_goal`, `list_goals` compatibly, or use explicit versioned replacements. Add `get_goal_progress(goal_id, as_of=None, period_start=None)` for measurable goals using deterministic aggregates. For incomplete periods report elapsed/remaining days, actual-to-date and target range; do not mark as failed before the period ends. Aspirational volume goals are not prescriptions or hard safety limits. Unknown coverage must be visible. Race progress may be limited to event details/status until Phase 3.

### 4.3 Partial subjective feedback

Current `record_subjective_feeling` requires energy, sleep_quality, soreness, stress and motivation, all integer 1–5. Make fields optional in the new contract and storage; require at least one actual observation or nonempty note. Keep old fully specified requests valid. Preserve existing ratings; do not backfill unknown fields with 3. Document scale direction (e.g. higher soreness/stress means more, higher energy/motivation means more). Preserve timestamps and original notes; multiple records/day allowed. Support clearing optional fields explicitly and safe retries (client-supplied idempotency key or equivalent documented mechanism). Free-form notes can be persisted without converting them to invented numeric scores. No unrequested automated diagnosis or extraction of sensitive conditions.

Activity-specific feedback is in Phase 2 because it integrates with workout adherence. A read model may expose the latest daily subjective observation independently of wellness sync.

## 5. Acceptance tests

- Historical recovery assessment ignores later records; shuffled input yields identical output; sparse metrics have separate dates and baseline counts; latest non-null value never participates in its baseline; all-null metrics are null.
- Mixed measurement type or unknown units handled transparently; missing HRV band is not fabricated. Reference changes preserve provenance.
- Sync successful with no new activities is distinguishable from failure, wellness gaps and never-synced state.
- Exact and rolling totals agree with hand-calculated fixtures; seven-day query does not mislabel truncated 28-day history; timezone/DST, month boundaries, partial weeks and known zero vs unknown tested.
- Existing populated database migrates, reimport preserves local records/links, backup can be restored to an isolated test database.
- Existing goal and plan CRUD/GPX contracts still pass; recurring goals without a deadline, multiple races and priorities, invalid metric/range combinations and incomplete periods tested.
- Athlete profile initially empty, partial updates preserve unchanged fields, temporary constraints expire correctly and null clears are explicit.
- Notes-only and single-rating feedback accepted; all-empty rejected; retries do not duplicate observations when idempotency is supplied.

## 6. Deliverables and phase gate

Implementation, migrations, tests, documentation and a short rollout report. Do not proceed to Phase 2 without authorization. Report any deferred nonmandatory logical export, changes to API names, or assumptions about source coverage. The updated Hermes skill will be developed separately against the resulting real MCP contracts.
