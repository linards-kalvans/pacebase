# Personal Fitness Data & Coaching Platform — High-Level Architecture

> **Scope and status:** This document includes a long-term architectural vision.
> Only Intervals.icu ingestion, SQLite persistence and local MCP stdio are
> implemented source/storage/transport choices. Other providers, imports,
> HTTP interfaces and example coaching workflows below are prospective, not
> available contracts. See the [implemented contract reference](coaching-v2-phase-1-contracts.md).

## 1. Purpose

The project provides a vendor-neutral data and integration layer for personal fitness, wellness, and training data.

Its primary responsibilities are to:

- ingest fitness and wellness data from one or more upstream aggregators, direct vendor APIs, platform health stores, or offline imports;
- maintain a normalized historical representation of that data;
- calculate reusable derived metrics and trends;
- expose the data and analytical capabilities through a stable MCP interface;
- allow arbitrary AI agents, applications, dashboards, or scripts to consume the same interface.

Hermes will initially use the platform as a personal running coach, but the data platform itself must not depend on Hermes or on any particular AI agent.

The intended separation is:

```text
┌────────────────────────────────────────────┐
│       Fitness Data + MCP Platform          │
│                                            │
│  ingestion → normalization → storage       │
│       → analytics → MCP/API                │
└─────────────────────┬──────────────────────┘
                      │
             stable public interface
                      │
             ┌────────┴─────────┐
             │                  │
             ▼                  ▼
          Hermes          Other agents /
                           applications
```

---

# 2. Architectural Principles

## 2.1 Agent independence

The core platform must not contain Hermes-specific concepts such as:

- Discord messages;
- Hermes memory;
- Hermes prompts;
- Hermes scheduling;
- Hermes-specific tool definitions;
- conversation state.

Hermes should interact with the platform exactly as any other MCP-compatible client would.

---

## 2.2 Fitness-device and source independence

Wearable vendors and upstream fitness platforms are considered replaceable data sources.

The preferred initial integration is:

```text
Garmin
   │
   ▼
Intervals.icu
   │
   ▼
Fitness Data Platform
```

However, the architecture must also support direct integration with vendor APIs where useful or necessary.

Possible source paths include:

```text
Garmin ───────────────► Garmin API ───────┐
Polar ────────────────► Polar API ────────┤
Coros ────────────────► Coros API ────────┤
Suunto ───────────────► Suunto API ───────┤
                                         ├──► Fitness Data Platform
Garmin / Polar / ... ─► Intervals.icu ────┤
Strava ───────────────► Strava API ───────┤
FIT / CSV files ──────► File import ──────┘
```

The platform must therefore depend on a normalized source-adapter interface rather than directly on Intervals.icu or on any individual wearable vendor.

Intervals.icu remains the preferred initial integration because it provides a useful vendor-neutral aggregation boundary, but it should not become an architectural dependency.

Direct vendor integrations may be valuable when:

- data is unavailable through an aggregator;
- vendor-specific metrics are useful;
- lower-latency ingestion is required;
- historical data can be retrieved more completely;
- a user does not use a supported aggregator;
- an aggregator changes its API, pricing, or availability.

Provider-specific capabilities may be exposed as optional extensions without affecting the common domain model.

---

## 2.3 Storage-engine independence

The domain model and business logic must not depend directly on SQLite, PostgreSQL, DuckDB, or another database engine.

Persistence should sit behind a repository/storage abstraction.

For example:

```text
Application / analytics
        │
        ▼
FitnessRepository
        │
   ┌────┼─────────┐
   ▼    ▼         ▼
SQLite PostgreSQL DuckDB
```

SQLite is a suitable default for the first implementation because the expected data volume is small and deployment is simple.

However, changing the storage engine should not require changing the MCP interface or analytical logic.

---

## 2.4 Raw data should remain recoverable

Where practical, data retrieved from upstream providers should be retained in its original or near-original form.

The system should distinguish between:

```text
RAW DATA
    │
    ▼
NORMALIZED DOMAIN DATA
    │
    ▼
DERIVED METRICS
```

This allows calculations to be reproduced and improved later without depending on the upstream provider retaining historical records forever.

---

## 2.5 Deterministic calculations before LLM reasoning

Calculations should be performed by code rather than delegated to an LLM.

Examples include:

- weekly running volume;
- rolling averages;
- training load;
- HRV baseline;
- resting-HR deviation;
- pace/HR relationships;
- aerobic decoupling;
- intensity distribution;
- workout compliance;
- personal bests;
- trend detection.

The MCP layer should expose these results as structured data.

The agent then performs higher-level interpretation:

> What does this mean, and what should I do about it?

---

# 3. High-Level System Architecture

```text
                    FITNESS DATA SOURCES

        ┌─────────────────────────────────┐
        │        Aggregator APIs          │
        │                                 │
        │  Intervals.icu                  │
        │  Strava                         │
        │  TrainingPeaks                  │
        └───────────────┬─────────────────┘
                        │
        ┌───────────────┴─────────────────┐
        │       Direct Vendor APIs        │
        │                                 │
        │  Garmin                         │
        │  Polar                          │
        │  Coros                          │
        │  Suunto                         │
        │  Fitbit / Whoop / Oura / ...    │
        └───────────────┬─────────────────┘
                        │
        ┌───────────────┴─────────────────┐
        │   Device / Platform Stores      │
        │                                 │
        │  Apple Health                   │
        │  Google Health Connect          │
        └───────────────┬─────────────────┘
                        │
        ┌───────────────┴─────────────────┐
        │        Offline Imports          │
        │                                 │
        │  FIT / TCX / GPX                │
        │  CSV                            │
        │  historical account exports     │
        └───────────────┬─────────────────┘
                        │
                        ▼

┌────────────────────────────────────────────────────┐
│             FITNESS DATA PLATFORM                  │
│                                                    │
│  ┌──────────────────────────────────────────────┐  │
│  │             Source Adapter Layer             │  │
│  │                                              │  │
│  │  IntervalsAdapter                            │  │
│  │  GarminAdapter                               │  │
│  │  PolarAdapter                                │  │
│  │  FitFileAdapter                              │  │
│  │  ...                                         │  │
│  └─────────────────────┬────────────────────────┘  │
│                        ▼                           │
│  ┌──────────────────────────────────────────────┐  │
│  │             Normalization Layer             │  │
│  └─────────────────────┬────────────────────────┘  │
│                        ▼                           │
│  ┌──────────────────────────────────────────────┐  │
│  │             Domain / Data Layer             │  │
│  │                                              │  │
│  │  activities                                  │  │
│  │  activity details                            │  │
│  │  wellness                                    │  │
│  │  athlete profile                             │  │
│  │  feedback                                    │  │
│  │  goals                                       │  │
│  │  plans                                       │  │
│  └─────────────────────┬────────────────────────┘  │
│                        ▼                           │
│  ┌──────────────────────────────────────────────┐  │
│  │              Persistence Layer              │  │
│  │                                              │  │
│  │       repository abstraction                │  │
│  │              │                               │  │
│  │        SQLite initially                     │  │
│  │        PostgreSQL etc. later                │  │
│  └─────────────────────┬────────────────────────┘  │
│                        ▼                           │
│  ┌──────────────────────────────────────────────┐  │
│  │              Analytics Engine               │  │
│  │                                              │  │
│  │  training trends                             │  │
│  │  load calculations                           │  │
│  │  wellness baselines                          │  │
│  │  running performance                         │  │
│  │  historical profiling                        │  │
│  │  workout analysis                            │  │
│  └─────────────────────┬────────────────────────┘  │
│                        ▼                           │
│  ┌──────────────────────────────────────────────┐  │
│  │                 MCP Server                  │  │
│  │                                              │  │
│  │  standardized tools/resources               │  │
│  │  independent of storage and source          │  │
│  └─────────────────────┬────────────────────────┘  │
└────────────────────────┼───────────────────────────┘
                         │ MCP
               ┌─────────┼───────────┐
               ▼         ▼           ▼
            Hermes    Claude      Other agent
               │
               ▼
        Coaching workflows
```

---

# 4. Core Platform Components

## 4.1 Source Adapter Layer

Source adapters isolate external APIs, file formats, authentication mechanisms, and provider-specific schemas from the remainder of the application.

Initial adapter:

```text
IntervalsAdapter
```

Potential direct vendor adapters:

```text
GarminAdapter
PolarAdapter
CorosAdapter
SuuntoAdapter
FitbitAdapter
WhoopAdapter
OuraAdapter
```

Other potential adapters:

```text
StravaAdapter
TrainingPeaksAdapter
AppleHealthAdapter
HealthConnectAdapter
FitFileImportAdapter
CsvImportAdapter
```

All adapters should expose the same domain-oriented operations where supported.

Conceptually:

```text
get_activities(start, end)

get_activity(id)

get_wellness(start, end)

get_athlete_profile()

sync_since(cursor)
```

Not every source will support every capability.

Adapters should therefore declare their capabilities explicitly, for example:

```text
activities
activity_streams
wellness
sleep
hrv
body_composition
training_metrics
historical_backfill
incremental_sync
```

The rest of the platform should not assume that a particular source provides all data categories.

Provider-specific fields can optionally be retained as source metadata without leaking them into the common domain model.

---

# 5. Normalized Domain Model

The domain model should represent fitness concepts independently from their source.

An initial model could include the following entities.

## Activity

Represents a recorded exercise.

Examples:

- running;
- cycling;
- hiking;
- football;
- walking;
- strength training.

Representative fields:

```text
activity_id
external_id
source
activity_type

start_time
duration
distance
elevation_gain

average_hr
max_hr

average_pace
average_speed

average_cadence

training_load

perceived_effort

raw_metadata
```

---

## ActivityDetail

Optional high-resolution data associated with an activity.

Examples:

```text
laps
heart-rate stream
pace stream
cadence
power
elevation
GPS track
```

Detailed streams should not need to be loaded during normal coaching queries.

---

## DailyWellness

One normalized record per day.

Possible fields include:

```text
date

resting_hr
hrv
sleep_duration
sleep_score

stress

readiness

weight

vo2max
```

Not every provider will supply every field.

Missing data should be represented explicitly rather than inferred.

---

## SubjectiveFeedback

Manual information that wearable sensors cannot reliably provide.

Examples:

```text
date

energy
leg_fatigue
soreness
motivation

perceived_effort

notes
```

This data should be considered first-class training information rather than merely conversation history.

---

## Goal

Represents an athlete objective.

Examples:

```text
race
distance
date
target_time

general_goal
target_weekly_volume
```

Goals belong to the platform rather than Hermes because other coaching clients may use them.

---

## TrainingPlan

Represents intended training.

The plan does **not** need to be synchronized back to the wearable.

Example:

```text
date
workout_type
description

planned_duration
planned_distance

intensity_target
purpose

status
```

Possible states:

```text
planned
completed
modified
skipped
```

---

# 6. Derived Analytics Layer

The analytics layer transforms historical observations into reusable features.

It should operate entirely independently from MCP or Hermes.

Example modules:

```text
analytics/
    volume.py
    load.py
    recovery.py
    running_efficiency.py
    intensity.py
    consistency.py
    personal_bests.py
    workout_compliance.py
    athlete_profile.py
```

Possible derived measurements include:

### Training volume

```text
7-day distance
28-day distance
weekly average
running frequency
longest run
```

### Training load

Potentially including:

```text
acute load
chronic load
load ratio
monotony
strain
```

The implementation should avoid presenting any single load metric as an objective measure of injury risk.

### Recovery context

Examples:

```text
HRV rolling baseline
HRV z-score

resting HR baseline
resting HR deviation

sleep rolling average

recent activity load
```

### Running efficiency

For suitable runs:

```text
pace vs HR
heart-rate drift
aerobic decoupling
cadence vs pace
pace at comparable HR
```

### Historical profile

A periodically recalculated athlete profile could summarize:

```text
typical weekly mileage

highest sustained volume

typical runs per week

historical long-run progression

personal bests

performance trends

training consistency

response to training volume
```

This profile provides agents with useful long-term context without requiring them to inspect thousands of historical activities.

---

# 7. Storage Architecture

The persistence layer should expose interfaces such as:

```text
ActivityRepository

WellnessRepository

FeedbackRepository

PlanRepository

GoalRepository

MetricsRepository
```

Application code depends on these interfaces rather than SQL.

For example:

```text
TrainingAnalytics
       │
       ▼
ActivityRepository
       │
       ▼
SQLiteActivityRepository
```

Later:

```text
TrainingAnalytics
       │
       ▼
ActivityRepository
       │
       ▼
PostgresActivityRepository
```

No analytics or MCP code should need to change.

---

# 8. Synchronisation

The platform should support both historical and incremental ingestion.

## Initial bootstrap

For the initial Intervals.icu-based deployment, the preferred path is:

```text
Garmin historical data
        │
        ▼
Intervals.icu
        │
        ▼
Fitness Data Platform
```

The platform then imports the available Intervals history using exactly the same normalized source adapter used for everyday synchronisation.

This avoids maintaining separate Garmin-specific and Intervals-specific historical pipelines for the default deployment.

The architecture nevertheless permits alternative bootstrap paths such as:

```text
vendor historical API ──────┐
vendor account export ──────┤
FIT / TCX archive ──────────┼──► source adapter ─► normalized history
aggregator history ─────────┘
```

---

## Incremental sync

A scheduled process periodically requests new or updated data.

Example:

```text
Intervals.icu
      │
      ▼
sync service
      │
      ├── new activities
      ├── modified activities
      └── wellness
      │
      ▼
local store
      │
      ▼
recalculate affected metrics
```

Synchronisation should be:

```text
idempotent
incremental
restartable
observable
```

The platform should maintain source IDs and modification timestamps so an activity is not duplicated.

---

# 9. MCP Layer

MCP is the primary AI-facing interface.

The important architectural rule is:

> MCP tools represent fitness and coaching-data concepts, not database operations.

Avoid exposing tools such as:

```text
execute_sql()
read_table()
```

as the primary interface.

Instead expose high-level capabilities.

## 9.1 Read tools (MVP, always available)

The server factory ``create_server(query_service, planning_service=None,
activity_feedback_service=None, workout_matching_service=None,
plan_adherence_service=None, coaching_context_service=None,
session_load_service=None, performance_service=None)`` registers fifteen
always-available read tools that serve normalized, computed data from the local
SQLite store:

| Tool | Purpose |
|------|---------|
| ``get_recent_activities(days, sport?, category?)`` | Recent activities within an athlete-local window |
| ``get_activity(activity_id, include_streams?)`` | Single activity detail, optionally with HR/pace streams (runs only) |
| ``get_daily_wellness(start, end)`` | Daily wellness records in a date range |
| ``get_training_summary(start, end)`` | 7-day and 28-day windows ending at ``end``, clipped to the inclusive query range |
| ``get_recovery_status(target_date?)`` | Latest measurements, 28-day baselines, deviations, method |
| ``get_trail_race_readiness(race_date, distance_m, elevation_gain_m)`` | Non-calibrated heuristic evidence and context for a trail race 1–62 local days ahead; legacy probability fields are deprecated and are not finish probabilities |
| ``get_training_readiness(target_date?)`` | Combined recovery and training context for a target date |
| ``assess_session_load(activity_type, distance_m?, duration_s?, elevation_gain_m?, planned_week_run_distance_m?)`` | Weekly projection and comparable prior activities |
| ``get_period_training_summary(start, end)`` | Exact inclusive interval and provider coverage |
| ``get_rolling_training_summary(as_of?, windows?)`` | Full trailing windows |
| ``get_training_history(start, end, group_by?)`` | Calendar week or month buckets |
| ``get_athlete_summary(as_of?, lookback_days?)`` | Compact covered history and recovery quality |
| ``get_recovery_quality(target_date?)`` | Per-metric baseline, provenance and missingness |
| ``get_data_quality(as_of?)`` | As-of observations and current operational sync metadata |
| ``get_trail_race_evidence(race_date, distance_m, elevation_gain_m)`` | Evidence without deprecated probability fields |

Every response includes ``schema_version`` (``"1.0"`` or ``"1.1"``
depending on the tool, ``"1.2"`` for readiness and session-load tools,
and ``"2.0"`` for the training summary). Recovery uses the same bounded
repository read in both recovery tools. It calculates each non-null
baseline from observations strictly earlier than that metric's latest
observation, inside the 28 calendar days ending at the assessment date.
Missing values and baselines are ``null``. See the [README](../README.md)
for the legacy aggregate flag, units, and SQLite snapshot procedure.

## 9.2 Planning tools (optional, gated by ``planning_service``)

When the factory receives a ``planning_service`` argument
(``create_server(query_service, planning_service)``), it registers
43 additional planning/state tools, for 58 total. These include the legacy
goals, plans and feelings below, typed goals, profile, constraints, plan
lifecycle and revisions. The CLI supplies all optional services: four feedback
tools, four matching/link tools, one each for adherence, context and
session load, and eleven performance-analytics and result tools, yielding 80
tools. See the
[Phase 1](coaching-v2-phase-1-contracts.md),
[Phase 2](coaching-v2-phase-2-contracts.md),
[Phase 2c](coaching-v2-phase-2c-contracts.md), and
[Phase 3](coaching-v2-phase-3-contracts.md) references for actual contracts.

The context read composes additive recovery and data-quality evidence, local
activity feedback, bounded goal progress and ordered upcoming races. Its
historical date bounds observations but does not reconstruct prior local
state. Race readiness is withheld when its trail method is inapplicable or
required route evidence is missing. Completion of an active audited plan is
an explicit version-checked lifecycle transition; closed plans cannot be
edited. See the contract references for exact limitations.

### Goals (5 tools)

```
create_goal(event, target_date, distance_m, ascent_m, status, gpx_xml?)
update_goal(goal_id, event?, target_date?, distance_m?, ascent_m?, status?, gpx_xml?)
delete_goal(goal_id)
get_goal(goal_id, include_route?)
list_goals(status?, limit?, offset?)
```

Goals represent athlete objectives (e.g. target races). The factory
accepts optional GPX XML for route parsing (hard-capped at 25 MiB);
parsed values override caller-supplied ``distance_m`` and ``ascent_m``.
The raw GPX XML is never exposed in responses. ``get_goal`` with
``include_route=true`` returns ``gpx_route_geojson`` for client
rendering. Soft-deleted goals are hidden from ``list_goals``.
Pagination ``limit`` is bounded to 1–100.

### Plans (5 tools)

```
create_training_plan(title, description, weeks, goal_ids)
update_training_plan(plan_id, title, description, weeks, goal_ids)
delete_training_plan(plan_id)
get_training_plan(plan_id)
list_training_plans(limit?, offset?)
```

Plans represent intended training with a nested ``weeks`` structure.
Each week carries a Monday-anchored ``week_start``, an ``outline``
string, and zero or more ``targets`` (kind, distance, duration,
ascent, description). ``update_training_plan`` replaces the entire
nested structure atomically. Plans can be linked to goals via
``goal_ids``. ``week_start`` is validated to be a Monday (weekday 0).

### Feelings (5 legacy + 2 versioned tools)

```
record_subjective_feeling(energy, sleep_quality, soreness, stress, motivation, note?, timestamp?)
update_subjective_feeling(feeling_id, energy?, sleep_quality?, soreness?, stress?, motivation?, note?, timestamp?)
delete_subjective_feeling(feeling_id)
get_subjective_feeling(feeling_id)
list_subjective_feelings(start?, end?, limit?, offset?)
record_subjective_feeling_v2(energy?, sleep_quality?, soreness?, stress?, motivation?, note?, timestamp?, idempotency_key?)
update_subjective_feeling_v2(feeling_id, patch)
```

Feelings capture manual self-assessments on an optional 1–5 scale for
energy, sleep quality, soreness, stress, and motivation. Higher
energy, sleep quality and motivation mean more/better; higher soreness
and stress mean more/worse. Unknown ratings stay ``NULL`` and are never
backfilled with 3. At least one rating or non-blank note is required.
An optional ``note`` free-text field and an optional ``timestamp``
(ISO-8601) are supported. Omitted ``timestamp`` defaults to the
athlete-zone current time. Multiple records per day are allowed.

The legacy tools keep their full-write contract and ``schema_version``
``"1.0"``. ``record_subjective_feeling_v2`` accepts partial observations
and a client ``idempotency_key``: the same key and canonical request
returns the original row and timestamp, a different request conflicts,
and retrying after deletion conflicts instead of resurrecting the row.
``update_subjective_feeling_v2`` applies a patch where omitted keys are
unchanged and a present ``null`` clears a rating or note; the final
observation cannot be cleared. Legacy reads of partial rows return
``schema_version`` ``"1.0"`` with unknown ratings as ``null``.

## 9.3 Response format

Legacy planning tools use ``schema_version: "1.0"``; versioned partial
feedback uses ``"2.0"``. List responses wrap as
``{"schema_version": "<tool-specific>", "<kind>": [...]}``. Compact
responses strip raw ``gpx_xml`` and ``route`` fields.

## 9.4 Error translation

All tools translate domain ``ValueError`` and ``NotFoundError`` into
a clear ``RuntimeError`` message — never database or traceback
details. GPX parsing failures (``InvalidGpxError``, a ``ValueError``
subclass) also surface as ``RuntimeError``.

## 9.5 Architectural placement

MCP is an adapter concern. It validates inputs, delegates once to its
service, and serializes outputs. No SQL queries, no analytics
calculations belong in MCP tools. The same service methods may be
reused by other interfaces (REST, CLI, notebooks) without duplication.

## 9.6 Example tools (prospective, not an API reference)

```text
get_recent_activities

get_activity

get_daily_wellness

get_recovery_status

get_training_summary

get_training_load

get_running_trends

get_athlete_profile

get_personal_bests

get_current_goals

get_training_plan

record_subjective_feedback

create_training_plan

update_training_plan
```

Potentially more analytical tools:

```text
compare_training_periods

analyse_activity

analyse_running_efficiency

analyse_training_consistency
```

The tool responses should be structured, stable, documented, and
small enough for efficient LLM consumption.

---

# 10. MCP vs Internal Analytics

MCP should not duplicate analytical implementation.

For example:

```text
MCP:
get_running_trends(days=90)
```

calls:

```text
RunningTrendService
```

which calls:

```text
ActivityRepository
MetricsRepository
```

The same service could later be reused by:

```text
REST API
CLI
web dashboard
notebook
mobile app
```

Thus:

```text
MCP = interface

not business logic
```

---

# 11. Hermes Integration

Hermes sits entirely outside the core project.

Its responsibility is orchestration and coaching.

```text
┌─────────────────────────┐
│ Fitness Data Platform   │
│                         │
│ data                    │
│ analytics               │
│ MCP                     │
└─────────────┬───────────┘
              │
              │ MCP
              ▼
┌─────────────────────────┐
│ Hermes                  │
│                         │
│ reasoning               │
│ planning                │
│ conversations           │
│ scheduling              │
│ coaching memory         │
│ notifications           │
└─────────────────────────┘
```

Hermes should contain:

```text
coach instructions
daily briefing workflow
weekly review workflow
training-plan reasoning
conversation memory
notification scheduling
```

It should not contain:

```text
Intervals API credentials
Intervals HTTP code
database queries
FIT parsing
training-load calculations
HRV statistics
```

---

# 12. Hermes Coaching Workflows

The following workflows and calls are conceptual illustrations, not supported
MCP signatures. Use the [implemented contract reference](coaching-v2-phase-1-contracts.md)
and the README for actual tools. Coaching, scheduling and recommendations remain
outside Pacebase.

## Daily briefing

Hermes requests something similar to:

```text
get_recovery_status(today)

get_training_summary(days=14)

get_training_plan(today)

get_recent_activities(days=3)
```

The platform returns structured facts.

Hermes converts them into a human-friendly briefing.

For example:

```text
Recovery appears normal.

HRV is near your 28-day baseline.
Resting HR is slightly elevated.
Yesterday's easy run produced normal HR drift.

Today's plan:
40 minutes easy running.

No modification to the plan is recommended.
```

---

## Post-activity review

After a newly recorded run becomes available:

```text
get_activity(...)

analyse_activity(...)
```

Hermes may ask the athlete for perceived effort and other subjective information.

It records this using:

```text
record_subjective_feedback(...)
```

The platform therefore retains subjective history independently of Hermes's chat history.

---

## Weekly review

Hermes retrieves:

```text
get_training_summary(7d)

compare_training_periods(
    recent=4w,
    previous=4w
)

get_running_trends(12w)

get_training_plan(next_7d)
```

Hermes then produces:

```text
last week's summary

progress towards goals

recovery observations

training consistency

recommended plan adjustments
```

---

# 13. Coaching Safety Boundary

The data platform should provide measurements and analytical observations.

Examples:

```text
HRV 17% below baseline

resting HR 7 bpm above baseline

sleep duration significantly below recent average

running volume increased 23% over four weeks
```

It should avoid turning these into unsupported medical claims.

Hermes can reason about modifying training but should remain conservative when uncertainty is high.

A useful principle is:

```text
good recovery
    → normally maintain plan

poor recovery
    → potentially reduce plan
```

rather than continuously escalating training whenever recovery metrics look good.

---

# 14. Project Boundary

The standalone project could therefore include:

```text
fitness-mcp/
│
├── sources/
│   ├── intervals/
│   ├── vendors/
│   └── files/
│
├── domain/
│   ├── activity
│   ├── wellness
│   ├── goal
│   ├── plan
│   └── feedback
│
├── storage/
│   ├── repository
│   └── sqlite
│
├── analytics/
│   ├── training_load
│   ├── recovery
│   ├── running
│   └── profiling
│
├── sync/
│
├── services/
│
├── mcp/
│
├── cli/
│
└── tests/
```

Hermes integration would live separately:

```text
hermes-running-coach/
│
├── prompts/
├── workflows/
├── scheduled_jobs/
├── coaching_policy/
└── config/
```

This separation allows `fitness-mcp` to become a useful open-source project independently.

---

# 15. Potential Standalone Project Vision

The data/MCP component could ultimately be described as:

> A self-hostable, vendor-neutral MCP server for personal fitness, wellness and training data.

Its value would not depend on Hermes.

Possible consumers could include:

```text
Claude Desktop
ChatGPT-compatible agents
OpenCode agents
Pi
Hermes
custom dashboards
Jupyter notebooks
home automation
mobile applications
```

Likewise, possible upstream sources could evolve beyond Intervals.

### Aggregator and fitness-platform APIs

```text
Intervals.icu
Strava
TrainingPeaks
other aggregation platforms
```

### Direct wearable/vendor APIs

```text
Garmin
Polar
Coros
Suunto
Fitbit
Whoop
Oura
other wearable vendors
```

### Device/platform health stores

```text
Apple Health
Google Health Connect
```

### Offline and historical imports

```text
FIT
TCX
GPX
CSV
vendor account exports
historical archives
```

Direct vendor APIs and aggregator APIs are complementary rather than mutually exclusive. A deployment may use several adapters simultaneously, while the normalized fitness-domain model provides a consistent downstream view.

---

# 16. Initial MVP Boundary

The first version should deliberately remain small.

### Data source

```text
Intervals.icu
```

### Storage

```text
SQLite
```

### Data types

```text
activities
daily wellness
goals
training plans
subjective feedback
```

### Basic analytics

```text
weekly running volume
running frequency
long-run progression
rolling HRV baseline
rolling resting-HR baseline
sleep trends
pace/HR trends
personal bests
training consistency
```

### MCP tools

The original vision anticipated approximately 8–12 high-level tools covering:

```text
activities
wellness
training summaries
running trends
athlete profile
goals
plans
feedback
```

### First consumer

```text
Hermes running coach
```

---

# 17. Future Extensions

The architecture should allow later additions without redesigning the core.

### More data sources

Aggregator and platform integrations:

```text
Intervals.icu
Strava
TrainingPeaks
```

Direct vendor integrations:

```text
Garmin
Polar
Coros
Suunto
Fitbit
Whoop
Oura
```

Device/platform health stores:

```text
Apple Health
Google Health Connect
```

Offline imports:

```text
FIT
TCX
GPX
CSV
vendor historical exports
```

### More sports

```text
cycling
strength training
football
hiking
swimming
```

### Additional context

```text
weather
calendar
body weight
nutrition
race calendar
injury / discomfort history
```

### Additional interfaces

```text
REST API
GraphQL
CLI
web dashboard
Python SDK
```

### More advanced analytics

```text
training-response modelling
race-performance prediction
personalized recovery models
training-block comparison
automatic workout classification
anomaly detection
```

These should remain optional capabilities layered around the same normalized domain model.

---

# 18. Architectural Summary

The key architectural decision is that the project consists of **two independent systems**:

```text
SYSTEM 1
Fitness Data + Analytics + MCP

responsible for:
    acquisition
    normalization
    persistence
    calculations
    fitness-domain state
    stable AI-facing API


SYSTEM 2
Hermes Running Coach

responsible for:
    reasoning
    coaching
    conversation
    scheduling
    plan adaptation
    notifications
```

They communicate only through the MCP interface.

This gives the project three useful properties:

**Vendor portability**

```text
Garmin → Polar
```

does not affect Hermes.

**Storage portability**

```text
SQLite → PostgreSQL
```

does not affect Hermes or the MCP contract.

**Agent portability**

```text
Hermes → another agent
```

does not affect ingestion, history, or analytics.

The resulting data/MCP service can therefore evolve into a standalone reusable project, while Hermes remains one opinionated application built on top of it.
