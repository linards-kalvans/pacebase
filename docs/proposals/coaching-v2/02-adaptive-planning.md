# Phase 2 — Adaptive training planning and coaching context

Status: proposed specification; implement only after Phase 1 is complete and this phase is authorized. Reconcile all contracts with the actual Phase 1 implementation.

## 1. Objective

Enable an external coach to maintain a coherent, persistent training plan, recommend a specific session, compare intended and completed training and revise future workouts without destroying past decisions. Pacebase validates and stores the coach's decisions and computes evidence; it does not generate workouts or call an LLM.

## 2. Phase 2A — Plan structure and lifecycle

Extend the existing `TrainingPlan → PlanWeek → PlanTarget` hierarchy rather than creating a parallel plan store. Existing plans have Monday-anchored weeks, three target kinds and full nested replacement; these must remain recoverable.

Proposed logical hierarchy:

```text
TrainingPlan (season or rolling plan)
  TrainingBlock (optional phase/purpose and date range)
    PlanWeek (Monday–Sunday, weekly structured objectives)
      PlannedWorkout (scheduled or flexibly assigned session)
```

A block is optional; do not require a fixed 12-week or 3–6 week periodization structure. Support planning at different levels of detail. Distant weeks may contain only objectives; the next seven days can be fully scheduled. No automatic plan generation.

### 2.1 Entities and invariants

| Entity | Required capabilities |
|---|---|
| TrainingPlan | Stable ID, title, description, linked goals, lifecycle status (draft/active/completed/archived), revision/version, timestamps |
| TrainingBlock | ID, phase/purpose, start/end dates, linked plan; optional where a simple weekly plan suffices |
| PlanWeek | Stable ID, week start, optional block, purpose, outline, structured sport-specific target ranges and frequency, recovery-week indicator if explicitly specified |
| PlannedWorkout | Stable ID, date or flexible week assignment, sport/category, workout type, purpose, optional distance/duration/ascent targets, optional intensity specification, description, priority, flexibility, status |

Use athlete-local dates, SI units, explicit nullable values. Support multiple sessions on a day and undated weekly objectives. Do not silently convert legacy undated targets into dated sessions: preserve their intent and link to migrated weeks. Do not infer phases, dates, status or workout completion from prose alone. Define how to resolve active plans: recommended initial policy is at most one active primary integrated plan for the athlete, with other plans draft/archived. If legacy data has multiple plans, migrate without selecting one arbitrarily.

Workout types should include easy, recovery, long, intervals, threshold, hills, trail, race, strength, mobility, cross-training, rest and generic/other. Use the existing activity category taxonomy for observed sport, and keep workout purpose/type distinct from source sport. A rest entry must not be treated as an exercise session. Allow an optional intensity target with explicit method (RPE, heart rate zone, pace, etc.), scale/units and range. RPE scale and zone reference must be explicit; no invented zone boundaries. Structured intervals/steps may be deferred; textual workout instructions are sufficient for the first implementation.

Illustrative plan week (not actual athlete goals):

```yaml
week_start: 2026-12-07
phase: base
purpose: aerobic endurance
targets:
  - metric: run_distance
    unit: m
    min: 30000
    max: 35000
  - metric: run_session_count
    unit: count
    target: 4
  - metric: strength_session_count
    unit: count
    target: 3
workouts:
  - date: 2026-12-08
    sport: run
    workout_type: easy
    purpose: aerobic endurance
    duration_min_s: 2400
    duration_max_s: 3000
    intensity: {method: rpe, scale: 0-10, min: 3, max: 4}
    priority: normal
    flexible: true
    status: planned
    description: Comfortable conversational effort.
```

Weekly goals (desired targets), plan weekly targets (current intention) and actual measurements must remain separate, even when they happen to have equal values. Contradictions or deviations should be surfaced, not silently resolved by altering the goal.

### 2.2 MCP contract

Extend existing create/get/list/update plan operations compatibly, or add versioned replacements. Add bounded read queries:

- `get_active_training_plan(as_of=None, include_weeks=False)` — active primary plan; explicit null/not found when absent; optional range-limited detail.
- `get_planned_workouts(start,end,plan_id=None,status=None)` — date-range query with flexible weekly items clearly indicated.
- `activate_training_plan(plan_id,expected_version)` — atomic transition, explicit handling of any existing active plan.
- `archive_training_plan(plan_id,expected_version)` — preserve history; retain legacy delete only with documented destructive semantics.

Plan creation and activation are distinct actions. Draft plans do not silently supersede active plans. Partial writes distinguish omit vs explicit null. Limit sizes, validate IDs/links and dates, reject malformed or ambiguous nested data. Return IDs, version and warnings after writes.

## 3. Phase 2B — Revision, feedback and adherence

### 3.1 Auditable revisions

Existing full nested plan replacement is insufficient for daily adaptation. Implement transactional updates using stable workout/week IDs and optimistic concurrency (`expected_version`). Preserve original and changed values, reason, timestamp, actor/source if available, and previous revision/version. Store either immutable snapshots or reconstructable patches, choosing the simpler reliable SQLite implementation; document retention and retrieval.

Proposed tools:

| Tool | Purpose |
|---|---|
| `validate_plan_revision(plan_id, expected_version, changes)` | Dry run; no persistence; return proposed diff and structural validation errors/warnings |
| `revise_training_plan(plan_id, expected_version, changes, reason, idempotency_key?)` | Apply atomic revision after explicit client request; return diff/new version |
| `list_plan_revisions(plan_id, limit, offset)` | Compact audit history |
| `get_plan_revision(plan_id, revision)` | Historical state/diff |

Changes may include rescheduling, replacement, cancellation, insertion, and future weekly target adjustment. Validate references, date ranges, status transitions and conflicts with declared availability. Availability or volume deviations may be advisory warnings; no deterministic injury-risk classifier or automatic exercise prescription. Preserve original planned values for later comparison. A completed workout must not be silently rescheduled or erased; factual corrections require a distinct audited action. Retried requests with the same idempotency key and payload return the original result, or reject conflicting reuse. Reject stale expected-version writes without partial mutation. Maintain backwards compatibility or explicitly version/deprecate the legacy full-replacement path so it cannot bypass revision history for new plans.

Hermes will decide when to ask for approval; Pacebase must not implement conversation state or approve changes autonomously. The validate/apply distinction lets any client implement confirmation.

### 3.2 Activity matching and workout state

Distinguish scheduled workout state (`planned`, `completed`, `modified`, `skipped`, `cancelled` or documented equivalent) from recorded activity and actual measurements. Record completion/link confidence and matching method (`manual`, `explicit`, `suggested`, etc.). No ambiguous match should automatically change a workout state.

Suggested tools:

- `find_workout_activity_matches(start,end,plan_id?)` — deterministic candidates based on athlete-local date, category, duration/distance and other available features; return evidence, not fabricated probabilities.
- `link_workout_activity(workout_id,activity_id,expected_version,...)` and unlink/correct equivalent — explicit link and audited transition. Use stable source identity internally across reimports.
- `update_workout_status(workout_id,status,expected_version,reason?)` — explicit updates for skipped, modified or untracked completed sessions. Do not require a wearable recording for strength training or other untracked exercise.

Support or explicitly document whether split recordings and multiple workouts in one activity are allowed. Never double count a single recorded activity in adherence totals. Imported activity data is not edited when a planned workout changes. Historical plans must remain interpretable after activity reimport, revision or archival.

### 3.3 Workout feedback

Add a locally authored activity feedback record, linked to stable activity identity and optionally the planned workout. Allow optional session RPE (0–10, documented anchors), perceived difficulty, enjoyment, discomfort/soreness notes and qualitative comments. Do not require all fields; require one meaningful observation. Distinguish existing source-reported exertion from a local rating; neither silently overrides the other. Allow notes-only submissions and explicit correction. Store timestamps, provenance and idempotency keys as appropriate.

Proposed read/write tools: `record_activity_feedback`, `update_activity_feedback`, `get_activity_feedback`, `list_activity_feedback`. Reuse Phase 1 partial-feedback validation and safe-update patterns. If needed, allow explicit feedback linked to an untracked planned workout without claiming a recorded activity exists.

### 3.4 Plan adherence analytics

Add `get_plan_adherence(plan_id,start,end,revision=None)` or equivalent deterministic read model. Compare planned-to-date and actuals for distance, duration, ascent, frequency and workout types, retaining separate units/categories. Report completed, modified, skipped, pending, unmatched and unknown coverage. Do not label future sessions missed or treat a missing recording as proof that a session was skipped. For an ongoing week report partial actuals and remaining targets; retain evidence of revised targets vs originally planned values. A rest day or recovery-driven modification is not inherently a failure.

Compute goal progress independently of plan adherence. Define whether a revision is used as the current comparison baseline or the original plan; expose both when practical. Link discrepancies to relevant workout/activity IDs without returning all raw streams.

## 4. Phase 2C — Aggregated coaching context

Implement a deterministic application-layer composition tool, not a second analytics engine:

```python
get_coaching_context(target_date=None, scope="daily", goal_id=None)
```

Recommended scopes and bounded defaults:

| Scope | Content |
|---|---|
| daily | Profile, constraints, recent feelings, freshness/recovery, 7d/28d context, current calendar week, active goals, today's workout and next key sessions |
| weekly | Daily essentials plus recent calendar-week history, planned vs actual, current/next week targets and constraints |
| season | Long-term athlete summary, active goals and race calendar, block-level outline, historical weekly trends |
| race | Selected competition, preparation evidence if supported by horizon, goal details, relevant plan context and limitations |

Return compact structured JSON, stable schema version, athlete timezone, `as_of`, units, missingness and warning codes. A scope-specific payload need not contain irrelevant keys; document it. No raw streams, GPX XML, full-year activities or giant nested plans by default. Reference stable entity IDs for drill-down. Limit counts/windows, paginate detailed tools separately. Compose existing services/repositories within the application layer, not by recursively calling MCP endpoints. Use consistent as-of semantics and a coherent read snapshot where practical; distinguish current known plan from true historical as-of revision when the latter is requested. Do not claim historical knowledge of data that was only written later.

Illustrative daily response shape:

```yaml
schema_version: 'proposed'
as_of: YYYY-MM-DD
timezone: Europe/Riga
data_quality: {wellness: ..., activities: ..., warnings: []}
athlete: {preferences: ..., active_constraints: []}
recovery: {hrv: ..., resting_hr: ..., sleep: ...}
subjective_feedback: {latest: ..., recent: ...}
training:
  rolling_7d: ...
  rolling_28d: ...
  calendar_week: ...
  recent_sessions: []
goals: {active: [], upcoming_races: []}
plan:
  active_plan_id: null
  version: null
  current_phase: null
  todays_workouts: []
  upcoming_key_sessions: []
  weekly_targets: []
  weekly_actuals: ...
```

The absence of a plan, goal, measurement, or feedback must not cause the entire context call to fail. Return null/empty as semantically appropriate, and reason codes for unavailable sections. No recommendation, subjective classification, autonomous write or plan changes from this tool.

### 4.1 Session load assessment enhancements

Extend existing `assess_session_load` for a proposed dated workout with optional structured intensity/purpose and planned workout ID. Preserve legacy calls. Clearly distinguish actual current calendar-week total, actual + proposed session, and optional remaining planned sessions projection. Avoid counting today's completed session twice. Use an explicit scenario/input date and comparable recent activities. Return unknown when necessary (e.g. no training load model for proposed intensity); do not infer physiological load from distance alone or present a fixed load ratio as an injury prediction.

## 5. Acceptance scenarios

Use deterministic synthetic data and exercise the real MCP interface where possible:

1. Athlete has no plan: daily context still provides training history and missing plan information.
2. Athlete has a race and a general volume goal: both appear in context, with intended plan targets distinct from aspirational goals.
3. Existing v2 legacy plans migrate with all goals/weeks/targets intact, no invented dates, active status or completion.
4. A draft week with multiple workouts/day and flexible sessions is saved, activated and retrieved; a second active plan is handled explicitly.
5. A proposed change is validated without writing; an applied change preserves original workouts and has an audit record. Stale and duplicate requests are safe; failure rolls back atomically.
6. A missed session is not counted as complete; a skipped or modified session is represented accurately; a future workout remains pending.
7. Ambiguous matching returns candidates rather than silently updating; manual linkage survives reimport; duplicate link attempts cannot inflate totals.
8. Workout feedback supports notes-only and RPE-only input and preserves upstream exertion separately.
9. Current-week plan adherence distinguishes actual, original plan, revised plan and missing data, including untracked strength completion.
10. Daily/weekly/race context remains bounded, uses local calendar dates and does not fetch raw streams by default. A distant race is returned even if the existing readiness calculation cannot assess it.
11. Session load projection avoids double counting and reports all assumptions.

## 6. Phase gate

Deliver migrations, tests, MCP contract examples, rollout notes and known limitations. Include example actual tool calls for daily context, plan creation, plan activation, revision validation/application and feedback so the separate Hermes skill author can use real signatures. Do not implement the Hermes skill itself. Do not proceed to Phase 3 without explicit authorization.
