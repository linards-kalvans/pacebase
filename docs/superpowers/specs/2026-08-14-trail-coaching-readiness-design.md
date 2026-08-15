# Trail Coaching Readiness Design

**Date:** 2026-08-14
**Status:** User-approved design; implementation not yet planned

## Purpose

Enable an MCP consumer to assess trail-race readiness, evaluate proposed training sessions, and support daily training briefings. Pacebase remains a vendor-neutral, local, read-only fitness-data service. Hermes or another consumer owns plans, race inputs, weather, manual check-ins, scheduling, and coaching language.

## User outcomes

A consumer must be able to:

1. Assess current trail-running ability through current load/trend, distance-and-elevation endurance, and strongest development limiter.
2. Assess a trail race within two months using race date, distance, elevation gain, and GPX-derived route facts.
3. Produce `suitable`, `stretch`, or `insufficient_evidence`, a heuristic probability range, confidence, evidence, and missing data.
4. Evaluate whether a planned run or cross-training session suits current load and recovery context.
5. Support automatic or on-demand daily briefing. Consumers can propose swaps, downgrades, or movement of one workout; weekly-volume changes require user approval.

Initial competition scope is trail running from 15 km to 50 km or longer. Other activity types contribute to training-load and fatigue context.

## Ownership and boundaries

```text
Race URL / GPX ──► Consumer fetches and parses route ─┐
Weather ────────► Consumer fetches ──────────────────┤
Plan, availability, check-in ─► Consumer state ──────┤
                                                     ▼
Pacebase MCP ◄── deterministic readiness/load facts ─┘
```

### Pacebase owns

- Stored activity and wellness data.
- Athlete-timezone query windows.
- Deterministic trail readiness, load trend, recovery context, and proposed-session analytics.
- Stable generic MCP read contracts and calculation metadata.

### Consumer owns

- Downloading and extracting GPX or zipped GPX.
- Converting route data to normalized race facts before an MCP call.
- Weather lookup.
- Race selection, training-plan persistence/versioning, availability, and optional subjective check-ins.
- Briefing delivery, recommendation wording, and approval workflow.

Pacebase stores no plan, goal, GPX URL, weather result, check-in, agent prompt, conversation state, or notification schedule.

### Finalized input sets

Each MCP call captures a deterministic input set: race readiness takes
`race_date`, `distance_m`, `elevation_gain_m`; training readiness takes an
optional `date`; session load takes `activity_type`, optional
`distance_m`/`duration_s`/`elevation_gain_m`, and optional
`planned_week_run_distance_m`. The MCP adapter records the call signature
and parameters for audit but does not persist race or plan state.

### Generic / no-persistence boundary

Pacebase does not persist race definitions, training plans, weather
results, or session proposals. Readiness and session-load tools are
generic fitness-domain contracts — they accept normalized facts and
return deterministic analytics. No consumer-specific configuration,
race calendar, or coaching decisions are stored.

## Safety and uncertainty

No Pacebase response diagnoses illness or injury, predicts injury, prescribes rehabilitation, or makes medical claims. Missing wellness must never imply recovery. Missing provider metrics remain null.

Suitability probability is a transparent, deterministic heuristic range, never a calibrated outcome forecast. Each response identifies its calculation method/version, evidence dates and ratios, confidence, and missing evidence. Sparse data produces a valid `insufficient_evidence` result or a low-confidence estimate with explicit gaps.

## Analytics model

Pure analytics calculate the following from normalized stored data:

| Signal | Calculation purpose |
|---|---|
| Load trend | Compare 7-day with 28-day running distance, duration, and elevation. Report other-sport provider load separately when present. |
| Trail endurance | Identify longest, highest-climb, and most comparable recent running activities. |
| Specificity | Measure recent running frequency, vertical exposure, distance-to-race ratio, and climb-to-race ratio. |
| Recovery context | Reuse existing wellness baselines/deviations and report missingness. |
| Session impact | Compare proposed activity load with current recovery, recent load, planned weekly load supplied by caller, and comparable completed sessions. |

A race assessment combines the signals into a suitability band, probability range, confidence, evidence, limiter, missing-data list, and method identifier. A proposed-session assessment returns measurements and comparative context, not an instruction to train, rest, extend, or substitute.

## Conceptual MCP contracts

Existing five MCP tools remain unchanged. New versioned generic read tools are added:

- `get_trail_race_readiness(race_date, distance_m, elevation_gain_m, ...)`
  - Returns suitability, probability range, confidence, evidence, training/load trends, endurance and specificity measures, limiter, missing data, and calculation metadata.
- `get_training_readiness(date?)`
  - Returns recovery context, current short/long training trend, latest activity context, and missing data.
- `assess_session_load(activity_type, distance_m?, duration_s?, elevation_gain_m?, planned_week_run_distance_m?)`
  - Returns weekly projection and comparable prior activities for a proposed session.

Exact parameter names, optional route facts, output shapes, schema versioning, and validation limits require contract review in implementation planning. The tools must remain generic fitness-domain contracts, never Hermes-specific commands.

## Example consumer workflows

1. Consumer downloads the GPX for the Siguldas Kalnu maratons on 23 September 2026, derives normalized 35 km / 1,600 m route facts, calls race readiness, then explains whether registration is suitable, a stretch, or poorly evidenced.
2. Consumer holds a planned easy 10 km run, fetches weather, calls training readiness and planned-session assessment for a 15–20 km trail extension, then proposes an action supported by measurements and confidence.
3. Consumer calls daily readiness and considers planned work, recent load, manual check-in, weather, and plan state before comparing bodyweight leg work with stretching. Pacebase supplies facts; consumer supplies the coaching choice.

## Reliability and performance

- Domain and analytics code must have no framework, HTTP, SQL, or MCP imports.
- Query service handles repository access and athlete-timezone boundaries.
- MCP adapter validates/translates only; it contains no SQL or calculation logic.
- Invalid date, distance, elevation, or load inputs return clear MCP validation errors.
- GPX/weather/network errors are handled outside Pacebase.
- Normal MCP reads remain under one second against 10,000 activities.
- All tests remain offline and deterministic.

## Test scope

- Unit tests for load, climb, comparability, limiter, confidence, heuristic ranges, missing values, and insufficient evidence.
- Application tests for athlete-local date windows and activity/wellness aggregation.
- MCP contract and validation tests for all three new tools.
- Performance coverage at 10,000 activities.
- No live Intervals, GPX, or weather calls.

## Explicit non-goals

- GPX parsing or URL download.
- Weather integration.
- Race, goal, plan, check-in, or coaching-decision persistence in Pacebase.
- Notifications and scheduler changes.
- Medical, injury, rehabilitation, or training-prescription claims.
- Calibrated or clinically validated race-finish probabilities.
