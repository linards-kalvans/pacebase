# Phase 3 — Performance, race and longitudinal analytics

Status: proposed specification; implement only after Phases 1 and 2, and after explicit authorization. Not a prerequisite for useful daily coaching. Prefer evidence-rich simple analytics over speculative prediction.

## 1. Principles

- All metrics are deterministic, versioned and explainable. Document sample selection, units, coverage and limitations.
- Never mix incompatible sports, HR measurement types, pace units or zone definitions.
- Missing streams, incomplete source history and untracked strength work remain visible; absence of evidence is not evidence of no activity.
- No diagnosis, injury-risk score, training prescription or uncalibrated finish probability.
- Avoid requesting large raw stream payloads into a local LLM context; compute summaries in Python and return optional drill-down separately.

## 2. Phase 3A — Workout and performance analytics

### 2.1 Individual workout analysis

Add `get_activity_analysis(activity_id, include_segments=False)` or equivalent. Reuse existing activity and stream access. Return summary metrics, data quality and analysis eligibility, with independently nullable results:

- Distance, moving/elapsed time where available, ascent, average speed/pace, HR, cadence, source load and subjective RPE.
- Splits/segments and time in intensity zones when stream data, zone definitions and sampling coverage are suitable; document elapsed vs moving-time treatment.
- Steady-state aerobic decoupling where eligible: use time-aligned valid HR and speed/distance data, omit warm-up/cool-down and interruptions using a documented rule, compare two comparable portions. One possible method is change in speed-to-HR efficiency ratio between halves; state exact sign convention and formula. Avoid applying to intervals, short runs or strongly heterogeneous terrain where the method is not interpretable.
- Comparable historical activities with criteria and sample count, not a cherry-picked best performance.
- Linked workout, intent, planned vs actual, and locally recorded feedback.

The tool must not label a run successful solely on a metric; the external coach interprets it. If raw streams are not present, return summary-only analysis with explicit reason codes, not a computed estimate disguised as a measurement. Validate variable sample spacing, pause handling, missing/zero HR, insufficient duration, invalid time alignment and unit conversions.

### 2.2 Intensity distribution

Add `get_intensity_distribution(start,end,sport?,group_by?,method?)`. Prefer time-based distribution from valid streams and effective-dated athlete/provider zones; if available upstream zone summaries have compatible semantics, retain provenance. Use appropriate metric/zone definitions per sport. Report time with known intensity, unclassified time and coverage. Do not derive a precise zone distribution from average HR alone. Distinguish time in zones from session classification. Do not make a fixed 80/20 ratio a universal training prescription.

### 2.3 Fitness trends and comparable aerobic performance

Existing `analytics/efficiency.py` fits pace versus average HR across qualifying runs. It can confound terrain, intensity, duration and workout type; a pooled slope is not a fitness trend. Preserve old behavior where needed but document this limitation. Add `get_fitness_trends(start,end,filters?)` or equivalent.

Start with simple transparent comparison cohorts:

- Sport/category, road/trail distinction where known, terrain/ascent or route similarity, comparable duration, steady intensity, known HR coverage.
- Compare pace/speed at comparable effort or HR, using summaries per time window. Report sample size, dispersion, selection criteria and direction of change.
- If data supports it, account for route, weather or elevation differences; never invent unknown environmental conditions. Keep unavailable adjustments explicit.
- Do not claim causal fitness improvements from uncontrolled comparisons. Return insufficient-evidence results for sparse/unmatched cohorts. Regression is optional, not a prerequisite; if used, handle constant predictor/zero variance as non-identifiable, not a meaningful zero slope.

Add personal best/benchmark summaries (`get_personal_bests` or equivalent). Distinguish official/user-confirmed competition results from inferred best segments; distinguish measured track/race distance from GPS-derived segment estimates. Specify distance/duration interpolation and stream quality requirements if computing segment bests. No prediction of a guaranteed race time.

### 2.4 Monthly and seasonal reporting support

Use existing Phase 1 history and Phase 2 adherence/goal progress APIs, with optional aggregated `get_progress_report(start,end,comparison_start?,comparison_end?)` if it materially reduces calls. Return comparable period coverage, volume/frequency/elevation, strength, planned/actual, intensity distribution where available, selected benchmark trends and active goals. Compare equal-length or calendar-equivalent periods and disclose partial periods; do not equate missing historical coverage with lower training. The agent formats the narrative and decides when to schedule it.

## 3. Phase 3B — Race route and preparation

### 3.1 Race metadata and GPX analysis

Extend existing race goals and GPX parser, not a new route store. Support race priority, terrain, distance/ascent, optional target time, qualitative objective, event URL, and result linkage (as established in Phase 1). Keep official event values distinguishable from derived GPX values when they disagree; do not silently overwrite official measurements. Existing GPX override semantics may need compatibility/versioning. Preserve existing input validation and GPX size/security limits. Use bounded route summaries by default; raw XML is not returned through ordinary coaching tools.

Add `get_race_course_analysis(goal_id, include_segments=False)` or equivalent. Return where data allows:

- Distance, elevation gain/loss and elevation extrema.
- Elevation profile in bounded, distance-based bins.
- Gradient distribution, major sustained climbs/descents, distances and ascent/descent per segment.
- Course-specific features directly supported by geometry/elevation. Technicality, surface, weather and aid stations are not inferable reliably from GPX alone; store separately if provided.

Document smoothing, thresholds, resampling, GPS noise effects and behavior when elevation is absent. Include GPX provenance and algorithm version. Do not return exact location/route detail to routine contexts unless explicitly needed. Test synthetic profiles, flat/short tracks, missing elevation, multiple track segments, invalid/non-monotone geometry, malformed/oversized GPX and legacy security fixtures.

### 3.2 Race preparation evidence

Build on existing `get_trail_race_readiness`. Replace/deprecate misleading probability semantics per Phase 1. Add race-specific evidence such as recent sustained volume, long-run duration/distance, ascent exposure, terrain-specific comparable runs and preparation history, with coverage and horizon constraints. Consider road races separately; do not reuse trail scoring unchanged for all races. Return individual dimensions and limiters; a combined score is optional and must be clearly heuristic, not probability. Do not combine disconnected historical maxima as evidence that the athlete has performed them together in one session. Do not force readiness assessments for far-future events; goals still remain retrievable and the coach can plan with historical context.

Suggested response:

```yaml
race_goal_id: ...
assessment_date: YYYY-MM-DD
method_version: ...
evidence:
  distance_exposure: {assessment: ..., coverage: ...}
  elevation_exposure: {assessment: ..., coverage: ...}
  recent_volume: {assessment: ..., coverage: ...}
  terrain_specificity: {assessment: ..., coverage: ...}
primary_limiter: null
missing_data: []
limitations: []
```

Do not infer technical trail capability or downhill readiness solely from ascent. No promise of completion, finish time, medical safety or injury avoidance.

### 3.3 Results and retrospective

Link race goals to actual recorded activities or explicitly reported result fields (official result, completion status, elapsed time, optional notes, source and timestamp). Support multiple activity recordings if needed with clear aggregation rules. Keep expected and actual results separate; no automatic goal completion from an ambiguous activity match. Retain preparation plan revision history and race-date as-of context for retrospective comparison. If a truly historical state cannot be reconstructed, label the limitation.

Add `get_race_retrospective(goal_id)` returning goal, course, actual result, relevant preparation summaries, plan adherence and feedback. The coach provides qualitative interpretation, lessons and future suggestions. A single event or small history does not calibrate success probabilities.

## 4. Phase 3C — Optional historical training-response analysis

Only begin if prior phases have generated sufficiently consistent history and feedback. Implement a descriptive, exploratory `get_training_response` read model if useful, with pre-specified exposure/outcome windows and transparent filtering. Candidate analyses:

- Observed recovery patterns after long runs or high-ascent sessions.
- Weekly load/volume ranges historically associated with sustained consistency.
- Patterns of strength plus demanding run sessions and next-day reported fatigue.
- Training blocks preceding past competitions, with comparable race type and coverage.

Report sample counts, uncertainty/dispersion, missingness, confounding and sensitivity to definitions. Explicitly label observational associations as non-causal. Avoid misleading individual predictions from sparse data or overlapping observations. Do not train a model for injury prediction or prescribe maximum safe mileage. Defer feature development when evidence is inadequate.

## 5. Acceptance criteria

- Synthetic streams with known time/HR/pace relationships yield expected splits/decoupling; invalid/sparse streams return reason codes; interval or unsuitable sessions are not misclassified as steady aerobic evidence.
- Zone calculations use time weighting, effective zone definitions, explicit units and coverage. No precise zone claims from aggregate HR alone.
- Trend comparisons use clearly defined comparable cohorts, handle insufficient samples/constant predictors and do not conflate road/trail terrain.
- Monthly/yearly comparisons handle partial periods and missing history correctly; no mixed-sport distance totals.
- GPX analysis retains provenance, handles missing altitude/invalid routes, bounds payload size and preserves existing parser security and backward compatibility.
- Race readiness exposes heuristic evidence and never labels it a calibrated success probability. Far-future race goals are still readable.
- Result linkage and retrospective preserve explicit user-confirmed outcomes and original preparation history; no duplicate activities in totals.
- Optional response analysis states sample sufficiency and non-causal interpretation. No LLM dependency introduced.

## 6. Deliverables

Versioned deterministic analytics and MCP contracts, tests, data-quality rules, documentation and compact example responses. Report unsupported metrics and source limitations explicitly. Preserve the separation of platform, Hermes skill and scheduling; no autonomous workout selection or notifications from Pacebase.
