# Coaching v2 Phase 3: integrated analytics contracts

This document describes the implemented Phase 3 integration subset for workout,
intensity, fitness-trend, personal-benchmark, race-course, race-preparation,
race-retrospective and composed progress-report analytics. It is additive to
[Phase 1 contracts](coaching-v2-phase-1-contracts.md) and [Phase 2
contracts](coaching-v2-phase-2-contracts.md). The standalone analytics modules
remain pure; this layer loads persisted evidence, selects effective zones and
GPX geometry, and exposes versioned MCP reads and one explicit result-link
write.

The nine tools are registered only when `create_server` receives a
`performance_service`. A server with no optional services still registers the
same fifteen read tools, and a planning-only server still registers the same
fifty-eight tools. With every optional service supplied, the total is
seventy-eight tools.

## Composition

```python
create_server(
    query_service,
    planning_service=None,
    activity_feedback_service=None,
    workout_matching_service=None,
    plan_adherence_service=None,
    coaching_context_service=None,
    session_load_service=None,
    performance_service=None,
)
```

The CLI builds a `PerformanceService(repository=..., gpx_parser=SafeGpxParser(),
tz=..., plan_adherence_service=..., activity_feedback_service=...)` and passes
it through the existing optional-service boundary. The adherence and feedback
dependencies are optional; without them the retrospective reports the relevant
missing-data code instead of inventing history, and workout analysis reads
local feedback directly from the repository when no feedback service is wired.

## Tool signatures

```python
get_activity_analysis(activity_id: int, include_segments: bool = False, decoupling_suitability: dict | None = None)
get_intensity_distribution(start: str, end: str, sport: str | None = None, group_by: str = "calendar_week", method: str | None = None)
get_fitness_trends(start: str, end: str, category: str | None = None, activity_type: str | None = None, min_duration_s: int | None = None, max_duration_s: int | None = None)
get_personal_bests(start: str, end: str, activity_type: str | None = None)
get_race_course_analysis(goal_id: int, include_segments: bool = False)
get_race_preparation_evidence(goal_id: int)
link_race_result(goal_id: int, result_id: int | None = None, activity_id: int | None = None, completion_status: str | None = None, elapsed_time_s: int | None = None, official_result: str | None = None, notes: str | None = None, source: str | None = None, recorded_at: str | None = None, is_primary: bool | None = None)
get_race_retrospective(goal_id: int)
get_progress_report(start: str, end: str, comparison_start: str | None = None, comparison_end: str | None = None, as_of: str | None = None)
```

Dates are ISO `YYYY-MM-DD` athlete-local calendar dates. Ranges are inclusive
and limited to 3,650 days. `None` means JSON null. The MCP adapter validates
arguments and translates domain validation and not-found errors into a clear
tool error without database or traceback details.

## Workout analysis

`get_activity_analysis` loads one stored activity, its persisted HR/pace
streams, the athlete's effective-dated zones, a bounded historical candidate
window and any explicitly linked planned workout, then calls the deterministic
workout module. The response is schema `1.0`, method `workout_analysis_v1`. It
always contains a provider-faithful summary; HR, pace, segments, intensity,
comparables, linked workout, decoupling and feedback status are independently
nullable with stable reason codes.

- `include_segments=False` returns no pace-derived splits. `True` adds
  pace-derived segments, usually one kilometre each, with a partial final
  segment when stream distance is not an exact multiple.
- Streams are aligned by exact timestamp only. No interpolation or nearest-
  neighbour filling is used. Mismatched timestamps are conservatively excluded
  from paired analysis and reported through alignment ratio and partial-
  alignment warnings; coverage is not invented. Gaps above the documented
  threshold remain excluded unobserved time, not proven pauses.
- Missing provider metrics remain null and appear in `missing_fields`; they are
  never replaced with zero.
- Per-activity intensity (`intensity`) is time-weighted from persisted streams
  and the effective date's compatible athlete zone family. It is emitted only
  when the activity has a supported sport, a usable zone definition, known
  zone time and stream coverage of at least 80% of the reported window.
  Otherwise `intensity` is null, `data_quality.intensity_coverage_ratio` still
  reports what was observed, and `eligibility.reasons` names the reason
  (for example `intensity_zone_definition_unavailable`,
  `intensity_no_known_time` or `intensity_coverage_below_threshold`). Time in
  zones is never inferred from average HR or average pace.
- `comparables` is a descriptive historical cohort, bounded to a 180-day
  lookback and 500 candidate rows. Criteria are the same sport category and
  normalized raw activity type, reported distance within ±15%, duration within
  ±20%, and reported ascent per kilometre within ±10 m/km of the target.
  Unknown elevation is excluded rather than assumed comparable. The response
  reports candidate and comparable counts, sample size, medians and median
  absolute deviation, a newest-first bounded item list, and
  `insufficient_comparable_samples` below three matches. It is not a
  best-performance list and a truncated candidate window is disclosed.
- `linked_workout` is the planned workout explicitly linked to the activity's
  stable identity, or null with `linked_workout_status` `not_linked`. It
  exposes intent (type/purpose/description), planned distance/duration/ascent
  ranges and intensity definition. `planned_vs_actual` reports objective range
  membership only; it never labels a session successful or a plan violation.
- `feedback` contains locally recorded activity feedback for the same stable
  identity, bounded to 50 rows, with `feedback_status` `recorded` or
  `not_recorded`. Nothing is matched by date, distance or sport.
- Aerobic decoupling is opt-in and never inferred from stored route data or a
  race goal GPX. The tool accepts an additive optional
  `decoupling_suitability` object with exactly `source`, `steady_effort`,
  `homogeneous_terrain` and `no_intervals`. The source must be a non-empty
  string of at most 200 characters and all three flags must be boolean `true`;
  otherwise the call is a tool error rather than a silent opt-in. The object
  is validated for shape but is a **caller attestation**, not terrain evidence
  Pacebase verifies. Activity rows retain no route/elevation geometry, and a
  caller-writable, mutable goal GPX cannot be tied to the recorded trace, so
  Pacebase neither loads nor infers terrain from anything race-related.
  Without the object, `decoupling: null` keeps
  `decoupling_suitability_not_established` plus, for running activities with
  both streams, `decoupling_activity_route_evidence_unavailable`. With a valid
  object the `stream_variability_gate_v1` duration, alignment and variability
  gates still apply; an emitted result reports `suitability_source` and
  `suitability_trust: "caller_attested_not_verified"`. Omitting the parameter
  preserves the previous call shape, so the input change is additive.
- Streams are stored only for running activities, so stream-derived analyses
  (HR, pace, segments, intensity) are running-only. Other activities return
  those fields null with an explicit unsupported-sport reason while summary,
  comparables, linked-workout and feedback evidence remain available.

## Intensity distribution

`get_intensity_distribution` computes time-weighted stream distributions from
persisted HR/pace streams and effective-dated athlete zones. Response schema is
`1.0`, aggregation method `time_weighted_stream_zone_aggregation_v1`.

- `sport` accepts a domain category (`running`, `cycling`, `swimming`,
  `strength`, `walking_hiking`, `other`) or an exact raw provider activity type
  such as `run` or `trailrun`. Omit it to include all matching activities;
  sports are still never merged into one distribution.
- `group_by` is `none`, `calendar_day`, `calendar_week` or `calendar_month`.
  Calendar weeks are Monday–Sunday and may extend beyond the requested range.
  Only buckets containing at least one considered activity are returned.
- `method` selects a compatible effective zone-method family. When omitted,
  the analytics selector uses the latest compatible effective family on each
  activity's local date.
- Each group contains one or more `distributions`. Distributions are separated
  when sport, metric, effective zone family, zone band geometry or coverage
  basis differs. They are never merged across incompatible definitions.
- Zone selection is effective-dated. Revisions on different dates produce
  separate distributions; missing bands are not filled from an older date.
- Every distribution reports known, unclassified, invalid, unobserved,
  observed and total seconds, coverage, coverage basis, zone bands and missing
  data reasons. `known_seconds + unclassified_seconds + invalid_seconds +
  unobserved_seconds` equals `total_seconds` up to floating-point rounding.
- Stream reads are bounded to 500 **running** activities per report; other
  sports consume no read budget because streams are not retained for them.
  Running activities are ordered deterministically and an evenly spread subset
  is read, so selection is not oldest-first or newest-first. Unselected running
  activities are marked `stream_read_budget_excluded` rather than `no_stream`,
  and all non-running activities are aggregated with no streams. Every affected
  duration stays visible as unobserved time. When any activity in a
  distribution was budget-unread, that distribution's `coverage` is suppressed
  (`null`) and its bucket reports
  `stream_budget_excluded_activity_count`; sampled coverage is never presented
  as full-population coverage. The report also returns `stream_read_count` and
  `stream_selection_basis`, and adds `intensity_stream_read_budget_exhausted`.
- Time in zones is not a session classification. The tool does not accept
  average HR or average pace and cannot derive a precise distribution from
  them.
- Median sample interval is per-activity and is not aggregated. It is null in
  aggregated distributions.
- The report adds `athlete_zones_not_configured` when no athlete zones exist
  and `no_matching_activities` when no activity qualifies.

Example:

```json
{"name":"get_intensity_distribution","arguments":{"start":"2026-11-01","end":"2026-11-30","sport":"running","group_by":"calendar_week","method":"manual_hr"}}
```

## Fitness trends

`get_fitness_trends` compares comparable cohorts between the earlier and later
halves of a range. Response schema is `1.0`, method
`cohort_median_pace_at_comparable_effort_v3`.

- Cohorts separate sport category, normalized raw activity type, reported
  ascent terrain bucket and duration bucket. `run`, `trailrun` and `treadmill`
  never share a cohort.
- Filters are `category`, `activity_type` (exact normalized raw type),
  `min_duration_s` and `max_duration_s` (inclusive seconds).
- The response reports per-window sample size, median pace and median absolute
  deviation, median average HR, pace-source counts, HR coverage when supplied,
  selection criteria and insufficient-evidence reasons.
- The local adapter evaluates steady intensity and HR coverage from persisted
  HR/pace streams with the documented `stream_variability_gate_v1` method. The
  gate requires both streams, valid and strictly ordered timestamps, at least
  90% exact-timestamp alignment with at least 60 aligned samples, HR and pace
  coverage of at least 90% of the reported duration, at least 1,200 seconds after
  excluding 10% warm-up, 10% cool-down and sampling gaps, and duration-weighted
  pace/HR coefficients of variation no greater than 8% and 5%. A session that
  fails a gate is explicitly `not_verified`; a session that cannot be evaluated
  stays `unknown`. Average HR alone never establishes steadiness.
- Stream evaluation is bounded by a hard read-attempt budget of 150 activities
  per earlier/later comparison window (300 total). Filters, sport scope and
  cohort-required metrics are applied before any read, so excluded activities
  consume no budget. The range split matches the cohort split, each window is
  ordered deterministically, and unused budget is not transferred. Activities
  beyond a window's budget stay unavailable and are counted in
  `steady_evidence_budget_skipped_activity_count`; filter/scope exclusions are
  counted separately. The response reports
  `steady_evidence_attempted_read_count`,
  `steady_evidence_evaluated_activity_count`,
  `steady_evidence_unavailable_activity_count`,
  `steady_evidence_budget_skipped_activity_count`,
  `steady_evidence_out_of_scope_activity_count`,
  `steady_evidence_sampling_fraction` and explicit warnings, so a bound never
  silently drops work.
- Selection within each window is evenly spread across its deterministically
  ordered activities, not oldest-first or newest-first. Sampled-out candidates
  remain in the population with unknown steady evidence, so a cohort containing
  any of them is conservatively insufficient and pace direction is suppressed.
  The response reports `steady_evidence_sampled_subset` and
  `steady_evidence_sampling_fraction`; it never drops activities or cohorts to
  manufacture coverage.
- A cohort is sufficient only when its samples pass the gate, both window
  coverage medians reach the threshold and median HR remains comparable. Pace
  direction is suppressed when evidence is insufficient.
- This is an uncontrolled observational comparison. It does not fit a
  regression, attribute change to fitness, adjust for weather or route, or
  claim causality. Unavailable adjustments remain explicit.

## Personal benchmarks

`get_personal_bests` returns inferred whole-activity running benchmarks plus
explicitly confirmed race results inside an explicit date range. Response
schema is `1.0`, method `provider_activity_summary_distance_bands_v3`. The
confirmed subset adds `official_benchmarks` and
`confirmed_benchmarks_method: "linked_race_result_confirmed_benchmarks_v1"`.

- Nominal distances are 5 km, 10 km, half marathon and marathon. A candidate
  must have a reported distance at or above the nominal distance and within 3%
  above it.
- Inferred `benchmarks` use only whole-activity provider totals. There is no
  distance or duration interpolation and no stream segment extraction.
  `evidence_type` is `inferred`, `distance_basis` is
  `provider_reported_activity_total`, `segment_derived` is false and
  `official_result` is null.
- `official_benchmarks` contains one best entry per nominal band from
  **explicitly linked race results**. No activity is auto-matched. A result
  qualifies only when its race goal stores category `running` (an unknown
  category is excluded rather than assumed), `completion_status` is `finished`,
  `elapsed_time_s` is positive and the race goal has a positive distance.
  DNF/DNS/unknown results and results without a reported elapsed time are
  excluded. Within a band, entries are ranked by comparable pace (elapsed time
  per kilometre), not raw elapsed time, because band members can have different
  measured distances. A non-finite computed pace is skipped, never published.
- Legacy race goals with `category` null (or any value other than `running`)
  are excluded from confirmed running benchmarks by design; no category is
  guessed and the goal row is not modified. To include such a goal, record a
  clearly running category through the supported goal interface.
- A confirmed entry reports `goal_id`, event, race date, result id, elapsed
  time, distance, pace, source and `evidence_type:
  "official_user_confirmed"`. Its `distance_basis` is
  `official_event_distance` only when the goal stores an official event
  distance; otherwise it is `goal_effective_distance`, which may be a GPX
  override or unverifiable legacy value. A user-confirmed result is therefore
  never presented with an invented official distance.
- Results are range-scoped by race goal date, not an all-time best.
  `official_benchmark_requires_explicit_race_result_link_and_reported_elapsed_time`,
  `segment_bests_require_activity_streams` and
  `measured_track_distance_not_distinguishable_from_gps_distance` remain
  listed as unsupported. No finish time is predicted or guaranteed.

## Race course analysis

`get_race_course_analysis` analyzes the stored GPX of an existing race goal. It
extends the existing goal and GPX parser rather than creating a second route
store. Response schema is `1.0`; the embedded course result is schema `1.1`,
method `race_route_analysis_v2`.

- The parser's existing 25 MiB cap and DTD/entity rejection apply. Raw XML is
  never returned through the tool. Oversized stored input is reported as
  `gpx_oversized`; other malformed or unsafe input is `gpx_unusable`.
- Track-segment (`trkseg`) boundaries are preserved through a new
  `SafeGpxParser.parse_geometry` method. The existing flattened GeoJSON
  `parse` behavior is unchanged.
- Derived distance, elevation gain/loss, elevation extrema, bounded
  equal-distance profile bins, gradient distribution, sustained climbs and
  descents, and per-segment summaries identify their methods and applied
  thresholds in `provenance`.
- Distance is 2D haversine surface distance. Elevation gain/loss uses raw
  adjacent-point differences without smoothing, so GPS elevation noise can
  inflate both. Gradients aggregate points over a minimum interval; short tails
  are reported as ignored.
- Caller-supplied official event measurements (`official_distance_m`/
  `official_ascent_m`) are integrated independently whenever non-null. They are
  echoed at the top level with `official_measurement_provenance:
  "caller_supplied_official"` (or `not_recorded`) and passed to the analytics
  module as `course.official`; `course.official_vs_derived` compares them with
  derived geometry. A missing official metric stays null and is never inferred
  from the effective value or GPX.
- The legacy effective `stored_distance_m`/`stored_ascent_m` keep their
  `stored_measurement_provenance: "unknown_not_official"` compatibility label
  and `stored_vs_derived` comparison. Effective provenance is exposed
  separately and accurately:
  - `stored_distance_source`/`stored_ascent_source` echo the persisted
    `distance_source`/`ascent_source` (`official`, `gpx`, `legacy_unknown` or
    null);
  - `stored_distance_attribution`/`stored_ascent_attribution` are
    `official`, `current_gpx`, `retained_gpx_history`, `legacy_unknown`,
    `gpx_unverifiable` or `not_recorded`. `retained_gpx_history` marks a
    compatibility value kept from an earlier route after a clear, a typed
    zero-length replacement or an elevation-less replacement; it is not a claim
    that the current GPX measured it. `gpx_unverifiable` means the current XML
    cannot be parsed well enough to attribute the value. A `legacy_unknown`
    effective value is never promoted to official, even though a separately
    recorded non-null official value remains official.
  - A non-null `official_*` value remains official regardless of the effective
    source, including on migrated rows whose effective source is
    `legacy_unknown`.
  - Derived values never overwrite either the effective or official values.
- GPX provenance is explicit: `gpx_provenance` is `goal_stored_gpx_xml` when a
  stored route is analyzed, and `geometry_provenance` is
  `safe_gpx_parser_segment_preserving` when the safe parser produced segmented
  geometry.
- `include_segments=False` clears per-track-segment summaries inside the
  service while retaining segment count in provenance. `True` returns them.
  The MCP adapter does not weaken this by post-processing.
- A goal without GPX returns `course: null` and `missing_data: ["gpx_missing"]`.
  Unparseable, malformed or type-erroring stored GPX returns `gpx_unusable`;
  input beyond the parser cap returns `gpx_oversized`; geometry with fewer than
  two usable points returns `invalid_route_geometry`. No metrics are invented.
- Surface, technicality, weather and aid stations are not inferred from GPX
  geometry. No route coordinates or exact location detail are returned by the
  MCP tool.

Example:

```json
{"name":"get_race_course_analysis","arguments":{"goal_id":1,"include_segments":true}}
```

## Race preparation evidence

`get_race_preparation_evidence` loads one stored race goal and the running
activities in its bounded lookback, then calls the deterministic module. The
response embeds schema `1.0`, method
`race_preparation_evidence_v2_individual_dimensions`.

- The assessment date is the athlete-local current day. Per-session evidence
  uses a 90-day lookback, recent volume uses four rolling seven-day buckets,
  and preparation history is bounded to 180 days. These are not calendar
  periods.
- Dimensions are `distance_exposure`, `elevation_exposure`, `recent_volume`,
  `terrain_specificity` and `preparation_history`. Each is independently
  nullable with its own coverage. A `supported` terrain claim requires one
  coherent session meeting every applicable threshold; historical maxima are
  never combined across sessions.
- Race terrain comes from the stored goal only when it is `road` or `trail`.
  Any other stored text is treated as unknown and reported in `missing_data`;
  it is never guessed. Treadmill and other running types provide no
  terrain-specific evidence.
- A race 113 or more local days ahead returns `assessment_state:
  "deferred_far_future"`: measured values and coverage remain for planning, but
  every dimension is `not_assessed` and no limiter is declared. A past race
  returns `event_passed` with the same suppression. Goals remain readable.
- `primary_limiter` can only name a `not_supported` or `partial` dimension.
  Missing evidence is never ranked as a performance limiter.
- No combined score, finish probability, medical claim or training
  prescription is returned.

Example:

```json
{"name":"get_race_preparation_evidence","arguments":{"goal_id":1}}
```

## Explicit race results

`link_race_result` writes one explicit actual result for an existing race goal.
It extends the existing goal identity and never creates a second goal store.

- A result is an explicit recorded-activity reference
  (`activity_id`), an explicitly reported outcome
  (`completion_status`, `elapsed_time_s`, `official_result`, `notes`), or both.
  Nothing is matched by date, distance or activity type.
- Re-linking the same goal and activity stable identity updates that row
  instead of duplicating the recording. Every unspecified field is preserved;
  pass ``is_primary=False`` to clear primary status. Omission never resets a
  stored reported result to a default.
- A reported-only result (no activity reference) is corrected in place by
  passing its ``result_id``. The id must belong to ``goal_id``; unspecified
  fields are preserved and no duplicate row is inserted, so correction cannot
  make retrospective result selection ambiguous. When ``activity_id`` is also
  supplied for an id update it must resolve to the identity already linked to
  that result.
- At most one result per goal can be `is_primary`. Marking a new primary clears
  the previous one in the same transaction. Without a primary, the
  retrospective does not choose among multiple recordings.
- `recorded_at` must be ISO-8601. A supplied value without an explicit UTC
  offset is interpreted as UTC by the MCP adapter for backward compatibility;
  the application service stores only timezone-aware instants. Omission uses
  the current UTC instant. `source` identifies where the reported outcome came
  from. Changing the adapter to reject naive input would be a breaking input
  change; it remains a documented compatibility normalization.
- Linking a result never changes the goal status, distance, ascent or target
  time. Expected and actual values remain separate.
- Storage is the additive SQLite v12 `race_results` table. Existing goals,
  plans, revisions and activities are untouched; the migration invents no
  historical results.

Example:

```json
{"name":"link_race_result","arguments":{"goal_id":1,"activity_id":42,"completion_status":"finished","elapsed_time_s":14400,"is_primary":true}}
```

## Race retrospective

`get_race_retrospective` returns the stored goal, bounded course analysis,
explicit actual results, race-date as-of preparation evidence, linked plan
adherence and local activity feedback. Response schema `1.0`, method
`race_retrospective_v1`.

- `results` contains every explicit result row. `selected_result` is populated
  only when exactly one result exists or exactly one is marked primary;
  otherwise it is null with `selected_result_reason`.
- `preparation_as_of_date` is the last full pre-race day for a past race and
  the current day for a future race. Race-day and explicitly linked race-result
  activities are excluded, so they cannot inflate preparation evidence. The
  evidence is recomputed from stored activities as of that date; it is not an
  archived readiness snapshot.
- For a future race, the plan-history revision cutoff is the current instant,
  not midnight at the start of today and never the future race date. Revisions
  created earlier today are therefore included, while a revision created
  between now and race day cannot be selected as if it were pre-race history.
  Adherence `as_of` remains the athlete-local current day, the returned
  `plan_history_cutoff` names the exact cutoff instant, and
  `race_not_yet_occurred` remains in `missing_data`.
- Linked plans come from the current plan-goal links, not a historical link
  record. A plan linked after the race can appear in the retrospective and a
  removed link can disappear. Adherence uses the newest immutable plan revision
  created strictly before local race-day start. The race start time is unknown,
  so the cutoff is local midnight at the start of race day and is returned as
  `plan_history_cutoff`. A revision created later on race day is treated as
  post-race. Manual-completion state is reconstructed from that selected
  revision, never from a newer race-day revision. Legacy unaudited plans,
  revisions not before the cutoff, missing, post-race or over-long plan windows
  are reported through `missing_data`; live rows are never substituted for
  unavailable history.
- Preparation and adherence both recompute from the current stored activity
  rows. Later imports, edits or deletions can therefore change the historical
  evidence this read reports. This limitation is always disclosed.
- Feedback is looked up only by the stable identities of explicitly linked
  activities. Feedback for other activities is not merged in.
- Goal metadata is the current stored goal; historical goal edits are not
  retained. This limitation is always disclosed.
- A single event or small history never calibrates a success probability. No
  finish-time, completion, medical or injury-risk claim is produced. The
  external coach provides qualitative interpretation and future suggestions.

Example:

```json
{"name":"get_race_retrospective","arguments":{"goal_id":1}}
```

## Progress report

`get_progress_report` composes one deterministic monthly or seasonal report
from the existing Phase 1 history, Phase 2 plan-adherence and goal-progress
contracts, plus the time-weighted intensity and inferred-benchmark analytics.
Response schema is `1.0`, method `progress_report_composition_v1`. It loads
report and goal-window activities and clean coverage for the composition,
resolves active goals once, and delegates every calculation to the pure
analytics modules. Intensity and benchmark evidence reuse the existing
analytics reads over the observed windows; no raw stream or GPX payload is
returned.

- The current period and the optional comparison period each report their
  requested boundaries and the observed slice actually aggregated. Category
  metrics remain separate for running, cycling, strength and the other approved
  categories; there is no mixed-sport distance total.
- `comparison_start` and `comparison_end` must be supplied together. A single
  bound or an inverted range is a tool error. A well-formed comparison must be
  equal length in days or a whole-calendar-month range with the same month
  count; overlapping periods and a comparison that extends beyond the
  observation cutoff are reported as non-comparable rather than compared.
- `comparison_status.totals_comparable` additionally requires both periods to be
  fully observed and both proven coverage statuses to be `complete`. Missing or
  partial coverage suppresses the numeric totals comparison and is reported in
  `comparison_status.warnings`; absence of data is never treated as lower
  training. When the current period is wholly unobserved, a supplied comparison
  is still classified independently: its relationship, coverage and
  beyond-cutoff reasons remain visible, but `totals_comparable` is always
  `false` and no totals are claimed.
- `as_of` defaults to `end`, but observation never extends past the
  athlete-local current day. A requested current period that extends beyond
  today is clipped at today, so future-dated activities and future coverage are
  never treated as observed. That period is marked partial with `observed_end`
  clipped; a comparison wholly after the cutoff has no summary instead of a
  fabricated zero. A requested current period whose end lies after today adds
  `report_period_not_yet_observed`. A future-only comparison does not add that
  report-level warning; its state is reported through `comparison_status`
  (`comparison_period_exceeds_as_of` / `comparison_period_not_observed`). If
  activity or coverage rows dated after today were dropped, the response adds
  `future_dated_evidence_excluded`. An explicit future `as_of` is also capped,
  but a report whose current period already ends on or before today is fully
  observed. A wholly future current report is not an error: `current.summary` is
  `null` with `current_period_not_observed`, intensity is explicitly unavailable
  with the same not-observed reason, and no comparison totals are claimed. An
  explicit `as_of` before `start` remains a validation error.
- Activities are persisted in UTC. With no configured athlete timezone, the
  report uses UTC day boundaries for fetching and aggregation, matching the
  source history contract. Goal progress is unavailable without a timezone
  (`timezone_required_for_goal_progress`) and adherence is unavailable without
  one (`timezone_required_for_adherence`); neither silently falls back to
  timestamp offsets.
- Active goals are evaluated with the existing goal-progress contract.
  Recurring goals are anchored at the calendar week or month containing
  `start`; any report window that does not exactly match that anchor period
  (longer or shorter) carries `recurring_goals_cover_anchor_period_only`, so
  consumers know goal progress can cover days outside the report. Goal progress
  requires an athlete timezone and is reported unavailable when none is
  configured. At most twenty active goals are composed; a larger set is
  truncated with an `active_goals_truncated` warning instead of silently
  dropping the overflow. A one-off goal whose stored effective start is more
  than 3,650 days before `start` is not composed, avoiding an unbounded history
  load; it is reported as `goal_history_exceeds_lookback:<goal_id>`.
  `no_active_goals` is not emitted when active goals exist but were excluded by
  that bound. Recurring goals stay bounded by their anchor week/month.
- Plan adherence uses the existing revision-aware plan-adherence contract: the
  active plan and its current immutable revision for the report window. It
  reports distinct unavailable reasons: `timezone_required_for_adherence`,
  `adherence_window_exceeds_limit`, `no_active_plan_for_adherence`,
  `adherence_service_unavailable`, `adherence_unavailable`, or
  `current_period_not_observed`. The report passes its own athlete timezone to
  the injected plan-adherence reader, so adherence activity and coverage
  boundaries match the current/comparison periods and goals instead of
  depending on the reader's default. An explicit reader timezone also defines
  the default `as_of` when omitted. A constructor timezone that was not
  explicitly configured is never forwarded to the query reader, so the reader's
  own boundaries survive. Adherence readers or query sources without the
  optional `tz` keyword keep their prior behavior, and the report does not
  silently reinterpret their boundaries. The adherence snapshot reflects the
  current plan revision, not a historical plan state at the report window;
  post-period plan edits are not reconstructed. When a retrospective selects a
  revision explicitly, manual-completion state is capped at that revision rather
  than borrowing a newer revision created later on race day.
- Intensity distribution is computed over the observed current window with
  `group_by: none`, so it reports one aggregate per sport/metric/zone family and
  never merges incompatible sports or zone definitions. When athlete zones or
  eligible streams are absent the payload reports the corresponding missing
  data; no zone time is inferred from average HR or average pace.
- Benchmarks are inferred whole-activity running bests. The payload reports each
  observed window independently: the current window under `current`, and the
  observed comparison window under `comparison` when one was requested. An
  observed comparison is still reported when the current period is wholly
  unobserved; the `current` entry is omitted rather than fabricated. Each entry
  includes its own `start`, `end` and `personal_bests`. They are not official
  results, measured-course certifications, segment bests or a statistical trend;
  interpret the comparison only when `comparison_status.totals_comparable` is
  true.
- The comparison period has no separate intensity payload. Adherence describes
  the current report window only. The external agent writes the narrative and
  decides when to run the report.

Example:

```json
{"name":"get_progress_report","arguments":{"start":"2026-03-01","end":"2026-03-31","comparison_start":"2026-02-01","comparison_end":"2026-02-28"}}
```

## Compatibility

- Existing MCP tool names, payloads and schema versions are unchanged. The new
  tools are registered only when a performance service is supplied.
  `get_activity_analysis` gains an optional `decoupling_suitability` argument;
  omitting it preserves the existing call and response behavior. Course and
  benchmark responses only add fields.
- Existing GPX parsing, goal override semantics and goal reads are unchanged.
- Existing recovery, training-history, planning, feedback, matching,
  adherence, coaching-context and session-load contracts are untouched.
- SQLite v12 adds only `race_results`. Upgrading from v11 or earlier preserves
  every existing row and invents no results.
- No provider call is made by any Phase 3 read. All calculations use persisted
  local evidence.
- No diagnosis, injury prediction, training prescription, calibrated success
  probability or finish-time guarantee is produced.

## Known integration limits

- HR and pace streams are persisted only for running activities, so time-based
  intensity distributions are usually unavailable for other sports.
- Steady intensity is established only by the documented stream variability
  gate; it does not prove terrain homogeneity, workout intent or an aerobic
  training effect, and activities without evaluable streams remain unverified.
- Decoupling is reachable only through an explicit, validated caller
  attestation of steady effort, homogeneous terrain and no intervals. Pacebase
  still does not verify terrain from stored data: activity rows have no route
  geometry and HR/pace streams have no elevation samples; a caller-writable goal
  GPX cannot be corroborated against the recorded trace, so unrelated race
  courses are never used. Emitted results carry
  `suitability_trust: "caller_attested_not_verified"`; ordinary calls stay
  unavailable rather than assuming flat or on-course.
- Race goals persist caller-supplied official distance/ascent separately from
  GPX-derived effective values since schema v13. Race-course analysis now
  consumes both independently, keeps the legacy effective-value compatibility
  label, and exposes source plus attribution so a retained earlier-GPX value or
  a `legacy_unknown` value is never shown as official.
- Workout analysis reports only explicitly linked planned workouts and locally
  recorded feedback for the same stable activity identity. It does not match a
  workout by date or distance, and planned-versus-actual is an objective range
  comparison rather than a success label.
- Race preparation evidence is running-specific. Road and trail terrain are
  distinguished only when the goal stores exactly `road` or `trail`; other
  terrain text is treated as unknown. Technicality, surface, weather, aid
  stations and downhill readiness remain unavailable.
- A result link is explicit. No activity is auto-matched. The current goal row
  is used for retrospective metadata because historical goal edits are not
  retained. Preparation and adherence recompute from current activity rows, so
  later imports, edits or deletions can change historical evidence, and linked
  plans come from current goal-plan links rather than a historical link record.
  Plan adherence can be reconstructed only from stored revisions and reports
  missing history rather than inventing it.
- The progress report composes intensity for the current window and inferred
  benchmark bests for the current and, when requested, comparison windows; it
  does not compute comparison-period intensity. Its adherence reflects the
  current plan revision rather than a historical plan state, explores at most
  twenty active goals, skips one-off goals older than the bounded lookback with
  an explicit warning, and reports unavailable sections with distinct reasons
  instead of fabricating them.
- The integration does not claim complete Phase 3 coverage: it covers workout,
  intensity, fitness-trend, personal-benchmark, race-course, race-preparation,
  retrospective, explicit result-linkage and composed progress-report reads.
  Optional historical training-response analysis (section 3C) remains out of
  scope.
