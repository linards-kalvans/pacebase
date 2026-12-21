# Coaching v2 Phase 2c read contracts

This document describes the implementation, not a
promise that proposed or future behavior has shipped. The server registers each
tool only when its corresponding service is supplied. The reads do not modify
plans, links, or activities and do not provide advice, diagnosis, injury
prediction, or a training prescription.

## Aggregated context

`get_coaching_context(target_date=None, scope="daily", goal_id=None)` accepts
ISO local dates and the scopes `daily`, `weekly`, `season`, and `race`.
`target_date` defaults to the athlete's current local date; `goal_id`, when
provided, must be a positive integer and identify an existing goal. The
response has `schema_version: "3.0"`, `scope`, `as_of`, `timezone`, `units`,
`athlete`, `recovery`, `subjective_feedback`, `training`, `goals`, `plan`,
`recovery_quality`, `data_quality`, `activity_feedback`, `warnings`,
`limitations`, and `missing`. Distances and ascent are in metres,
durations in seconds, and session counts are counts.

All scopes include rolling 7- and 28-day training summaries, calendar-week
to date, current-known active goals and upcoming races, current-known active
plan identity, profile, constraints, recovery, and subjective feelings. Missing
sections use null or empty values and applicable codes; recovery itself can
report insufficient data. Recovery quality adds per-metric freshness, baseline
and HRV type evidence without replacing legacy recovery. Data quality separates
as-of observations from current operational sync status, explicitly marked by
`operational_metadata_is_current`. Dedicated quality tools provide full detail.
Subjective feelings and activity feedback are separate records.

Activity feedback includes at most five records ranked by occurrence date
descending, then creation time and ID; undated records rank last. Entries
include stable activity identity or planned workout ID, `occurrence_date` and
`occurrence_basis`. Tracked feedback uses the activity's athlete-local start
date only when it is in the recent activity window; otherwise it is explicitly
marked missing or outside that window. Untracked feedback uses the scheduled
date of its linked workout, including a historical plan workout when available;
flexible undated and missing workouts are labeled rather than assigned a date.
Feedback includes local `session_rpe`. Records created after the athlete-local
end of `as_of` are excluded; at most 200 newest records are scanned, with
`activity_feedback_scan_truncated` if the scan cannot establish completeness.
Values and links are current stored values, not versions reconstructed as of
the date. Unavailable feedback and expected quality-data errors are reported
through missing and warning codes.
Occurrence ordering applies only within the scanned records; a truncated scan
can omit feedback for a more recent activity.

| Scope | Additional payload |
|---|---|
| `daily` | Recent sessions, today's scheduled and flexible workouts, upcoming key sessions, current week and weekly targets. |
| `weekly` | Recent sessions, weekly history, today's scheduled and flexible workouts, upcoming key sessions, weekly targets, current and next plan weeks with workouts, and compact adherence for the calendar week. |
| `season` | Weekly history, long-term athlete summary when available, and bounded plan blocks and weeks without workout lists. |
| `race` | Bounded plan weeks, compact adherence for the preceding 28 days including the target date, and `preparation` with goal progress and readiness. |

With an active plan, scope-specific keys not listed for that scope are omitted,
not necessarily null. With no active plan, the implementation instead returns a
common empty plan shape and reports `no_active_plan` and `active_plan` missing.
`adherence` appears only for weekly and race; `preparation` only for race.
The compact adherence section omits per-workout rows; use
`get_plan_adherence` for detailed evidence. The context omits raw streams,
GPX XML, and full nested plans. Profile zones and HRV references are counts,
not full details. Use dedicated tools for drill-down.

Lists are capped: recent sessions 10, feelings 7, active goals 20, upcoming
races 10, activity feedback 5, goal progress 5, constraints 20, today's workouts 10, upcoming key sessions 5,
workouts per displayed week 20, blocks 12, plan weeks 16, week targets 10,
history periods 12, and adherence weeks 6. The separate `weekly_targets` list
in daily and weekly scopes is also capped at 10 and has a
`weekly_targets_truncated` flag; serialized weeks report
`week_targets_truncated` in their warnings. Some source
queries already request their cap, so a false truncation flag does not prove
that additional source records do not exist. Truncation flags and warnings
apply where emitted, not uniformly to every list.

Daily and weekly `goals.progress` contains active volume and consistency
goals, ranked current, future, then expired, with applicability and progress
coverage. It scans at most 300 per type; `progress_truncated` also indicates
an incomplete scan, not just a list exceeding five. Active goals and progress
are current-known state, not historical snapshots.

An explicit `goal_id` selects that goal in any scope. Without it, race scope
selects the earliest active upcoming race, ordered by target date then ID;
`upcoming_races_truncated` detects an extra result. Race readiness requires a
current-day assessment, an eligible running/trail race, positive distance and
known ascent. Non-running or exclusively non-trail categories are rejected;
unknown or mixed terrain and unspecified category carry applicability caveats.
Unknown ascent is not treated as zero. Past dates and dates beyond 62 days
are unavailable; the underlying readiness service also rejects same-day
races. Responses give a reason and use the existing heuristic, not a verdict.

### Historical limitation

A non-current `target_date` adds `historical_as_of_limitations` and
`historical_plan_state_unavailable`; future dates also add
`future_target_date`. Date-bounded measurements use the requested date where
supported, but the active plan, its structure, profile, and active-goal
selection are current-known state, not reconstructed historical state.
The result is not a point-in-time database snapshot. For an explicitly
selected plan snapshot, use the adherence revision argument below; this does
not reconstruct historical activity values.

## Plan adherence

`get_plan_adherence(plan_id, start, end, revision=None, as_of=None)` accepts
positive plan and optional revision IDs and inclusive ISO local dates spanning
at most 366 days. `as_of` defaults to the current local date. Without
`revision`, the live plan is the comparison basis; with it, the selected
revision snapshot is used. Revision 1 is the original baseline when available;
otherwise `original_plan_revision_unavailable` is reported. The tool does not
reconstruct pre-audit history. Its recorded activity inputs are current stored
rows in the requested date window, including when a revision is selected.

The payload contains plan and window metadata, comparison, totals, coverage,
categories, weeks, workout evidence, and warnings. Planned aggregates use the
`min_max_midpoint` method; missing measurements remain explicit. Today's
unresolved and future workouts are pending, past unresolved workouts unknown,
and explicit skips separate. Recorded and manual untracked completion are
distinguished; no recorded metrics are fabricated for an untracked workout.
Rest and cancelled workouts are excluded from training totals. Stable activity
identities prevent duplicate actual counting.

Provider coverage is evaluated separately for each observed week, clipped to
the requested range and `as_of`. A request that does not cover the whole
observed portion of a week is partial even if its included days are covered.
The implementation also marks coverage partial when `as_of` is the week's
Monday, even if that day's provider coverage is complete.
Weekly target `actual_value` and `remaining_value` require complete provider
coverage and no manual-untracked uncertainty for that week; they can also be
null when the relevant metric or target is unavailable. This exactness gate
applies to all target metrics, not only session counts. The weekly
`exact_actual_available` and `manual_untracked_uncertain` fields expose the
gate. `recorded_actual_value` and `observed_actual_value` expose observed
evidence separately, even when exact values are unavailable. Coverage does not
guarantee that every recorded activity has every metric: inspect
`actual_missing` before interpreting metric sums. Session-count
targets include manual untracked completions only when an as-of revision
snapshot proves them. Otherwise `manual_untracked_completion_as_of_unknown`
warns that their historical knownness cannot be established. Differences
between the selected plan and the as-of snapshot also produce
`manual_untracked_as_of_differs_from_current` and mark affected weeks
uncertain, including when a historical manual completion is no longer present
in the selected plan. Workout classifications reflect the selected plan, not
necessarily the as-of snapshot. Current plan
status and selected revision are not automatically reconstructed as of the
requested date; activity values are current stored rows, filtered by local date
through `as_of`. Links outside the window are distinguished from identities
not found locally.

For example, call `get_coaching_context` with
`{"target_date":"2026-12-09","scope":"daily"}` and call
`get_plan_adherence` with
`{"plan_id":1,"start":"2026-12-07","end":"2026-12-13","as_of":"2026-12-09"}`.
Use the actual returned plan ID.

For an MCP integrator, the following is a request and a representative
**excerpt** from its structured tool result, not a complete response:

```json
{"name":"get_coaching_context","arguments":{"scope":"daily"}}
```

```json
{
  "schema_version": "3.0",
  "scope": "daily",
  "activity_feedback": {"recent": [], "recent_truncated": false},
  "goals": {
    "active": [],
    "active_truncated": false,
    "upcoming_races": [],
    "upcoming_races_truncated": false,
    "progress": [],
    "progress_truncated": false
  }
}
```

The full result also contains the quality, training, plan and diagnostic
sections described above. Empty lists here illustrate a database without those
records; they do not prove provider coverage.

## Session-load projection

`assess_session_load_v2(activity_type=None, distance_m=None, duration_s=None,
elevation_gain_m=None, scenario_date=None, planned_workout_id=None,
intensity=None, purpose=None, include_remaining_planned=True)` is registered
when the session-load service is supplied. Schema 3.0 reports observed `garmin_training_load` and sample counts. The original
`assess_session_load` remains available. At least `activity_type` or
`planned_workout_id` is required. The scenario date defaults to athlete-local
today. Explicit metrics override planned workout targets; otherwise a target
range uses its midpoint, or its sole bound. The response identifies metric
sources and retains structured intensity as evidence, not a load calculation.
Intensity requires a method and a range; RPE requires an explicit numeric scale,
and other supported methods require a scale or unit.

The response separates actual week through the scenario date, the proposal,
actual plus proposal, optional remaining planned workouts, and the projected
week total, with category breakdowns, coverage, missingness and warnings.
Already linked recorded workouts are not counted twice. Ambiguous unlinked
same-day planned rows are excluded from remaining projections and reported.
An undated flexible row is excluded if its category matches the proposal or
any recorded activity in the same week through the scenario date, even if
the recorded activity was on a different day. These exclusions report
ambiguity, not a confirmed match; other eligible flexible rows remain in the
projection. An explicit unplanned
proposal overlapping a same-day activity remains counted but warns of
uncertainty. A planned proposal overlapping an unlinked same-day recording is
excluded. No identity is inferred from similarity. Historical scenarios do
not reconstruct plan state and cannot include remaining planned workouts.
Incomplete provider coverage and missing metrics limit interpretation;
training load is not inferred from distance, intensity or planned targets.
No injury risk or prescription is produced.

For example, call `assess_session_load_v2` with
`{"activity_type":"Run","distance_m":8000,"duration_s":2700,"scenario_date":"2026-12-09","intensity":{"method":"rpe","scale":"0-10","min":3,"max":4},"include_remaining_planned":true}`.
Alternatively supply a returned `planned_workout_id` to use its targets.

## Links and persistence

Matching, explicit link transitions, revision snapshots, and schema v10
upgrade behavior are documented in
[Phase 2 contracts](coaching-v2-phase-2-contracts.md). In particular, link
uniqueness is global across plans, including archived plans; a historic live
link must be explicitly unlinked before reuse. Revision snapshots preserve the
earlier plan state but are not a database backup.
