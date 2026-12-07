# Race measurement provenance: official values and GPX-derived effective values

Status: implemented storage, planning-service and race-course consumer
contract (schema v13). The course read consumes the fields described under
[Consumer integration](#consumer-integration); the legacy combined
`stored_measurement_provenance` label is retained for compatibility.

This note extends [Phase 3 contracts](coaching-v2-phase-3-contracts.md) and the
[Phase 3 specification](proposals/coaching-v2/03-performance-and-race-analytics.md)
section 3.1. It documents how a race goal keeps an official event measurement
and a GPX-derived measurement at the same time, and what the migration does and
does not claim about older rows.

## Problem

The legacy goal model stored one effective `distance_m`/`ascent_m`. When a GPX
was supplied, the parser result replaced the caller-supplied values, so the
official event measurement was lost. Phase 3 requires official event values to
remain distinguishable from derived GPX values and forbids silently overwriting
official measurements.

## Stored model (schema v13)

`goals` gains four nullable columns:

| Column | Meaning |
| --- | --- |
| `official_distance_m` | Caller-supplied official distance in metres. `NULL` when none was supplied. |
| `official_ascent_m` | Caller-supplied official ascent in metres. `NULL` when none was supplied. |
| `distance_source` | Origin of the effective `distance_m`: `official`, `gpx`, `legacy_unknown` or `NULL` (no effective value). |
| `ascent_source` | Origin of the effective `ascent_m`, same domain. |

The existing `distance_m`/`ascent_m` remain the *effective* measurements used by
existing consumers and keep the legacy precedence. The migration does not rewrite
them.

Invariants enforced by SQLite `CHECK` constraints:

- official values are non-negative when present;
- sources are one of the three documented values or `NULL`.

Domain invariants (`Goal.__post_init__`):

- `distance_source`/`ascent_source` must be one of the documented values;
- a source of `official` or `gpx` requires its effective measurement to be
  present, so a source never outlives the value it explains.

## Planning-service semantics

`PlanningService.create_goal` (used by both `create_goal` and `create_goal_v2`):

- Effective distance/ascent are resolved exactly as before:
  - GPX distance wins, including a zero-length route for race goals;
  - a zero-length route does **not** override a typed non-race distance;
  - a parsed ascent wins only when the GPX contained elevation, otherwise the
    caller ascent is kept.
- The caller-supplied distance/ascent are stored independently as
  `official_distance_m`/`official_ascent_m`.
- `distance_source`/`ascent_source` record which value produced the effective
  measurement.

`PlanningService.update_goal` (legacy keyword patch; `None` means “not supplied”):

- supplying `distance_m`/`ascent_m` updates both the effective measurement and
  the official record, and sets the source to `official`;
- supplying only a GPX updates the effective measurements and sources to `gpx`
  where the parser produced a value, and leaves the official record untouched;
- a field that is not supplied keeps its effective value, official value and
  source, so patching ascent never erases the official distance and vice versa.

`PlanningService.update_goal_typed` (explicit-null patch):

- `distance_m`/`ascent_m` keep the legacy meaning and, unless an explicit
  official field is supplied in the same patch, also set the official record;
- `official_distance_m`/`official_ascent_m` change only the official record;
  they never change the effective value or its source, so a GPX-derived
  effective value cannot be silently relabeled official;
- a GPX patch still wins the effective value while preserving the official
  record;
- clearing `gpx_xml` keeps the effective and official values, matching the
  legacy behavior where removing the route did not erase the stored
  measurement. The recorded source is retained as the historical origin of the
  effective value.

## Legacy-compatible edge cases

Two legacy behaviors are deliberately preserved. They can leave a retained
effective value whose origin is an earlier GPX, so consumers must not assume the
current `gpx_xml` explains every `gpx`-sourced effective value.

### Replacing or clearing a GPX that has no elevation

When a GPX carries no elevation data the parser returns `ascent_m = None`.
The service then keeps the existing effective ascent instead of erasing it:

- replacing the GPX (legacy `update_goal` or typed `update_goal_typed`) keeps
  the previous effective ascent, which may be derived from the *previous* GPX,
  and leaves `ascent_source = 'gpx'`;
- if the replacement GPX also yields a distance, the effective distance comes
  from the new GPX while the effective ascent still comes from the old one;
- clearing `gpx_xml` likewise keeps the prior effective ascent and its `gpx`
  source.

This is compatibility behavior, not a statement that the current GPX measured
that ascent. An explicit `ascent_m` in the same write replaces it and sets the
source to `official`. Consumers should report a retained `gpx` ascent as derived
from stored history, and should not attribute it to the current route when the
current route lacks elevation.

### Zero-length GPX asymmetry

A zero-length GPX (for example repeated identical points) is handled
differently by each write path. These are the pre-existing semantics, kept
unchanged:

| Path | Race goal | Non-race goal |
| --- | --- | --- |
| `create_goal` | zero-length distance overrides caller distance | zero-length distance does **not** override; caller distance kept |
| legacy `update_goal` with GPX | zero-length distance overrides effective distance | same override |
| `update_goal_typed` with `gpx_xml` | zero-length distance is ignored; effective distance kept | same ignore |

The rationale is historical: creation guarded typed non-race benchmarks, the
legacy patch applied the parsed distance unconditionally, and the typed patch
required a positive parsed distance. Effective ascent follows the same
elevation-present rule as above. New code must not "fix" this asymmetry without
an explicit compatibility review.

## Migration and historical limitation

v13 is additive. Existing rows keep `distance_m`/`ascent_m` byte-for-byte and
receive:

- `official_distance_m`/`official_ascent_m = NULL`;
- `distance_source = 'legacy_unknown'` where the effective distance was
  non-null (and `NULL` otherwise);
- `ascent_source = 'legacy_unknown'` where the effective ascent was non-null
  (and `NULL` otherwise).

Consequences, deliberately conservative:

- A historical value is **never** claimed official. There is no way to
  reconstruct whether a pre-v13 value came from an event entry or a GPX
  override, so it is not copied into the official columns.
- `legacy_unknown` is not written by new application code. It is an honest
  description of unverifiable history, not a third kind of measurement.
- Consumers that want “official vs derived” must treat a `legacy_unknown`
  *effective* value as unknown provenance and must not compare it as official.
  A non-null `official_*` value is separate and remains official even when the
  effective source stays `legacy_unknown`.
- If an operator can establish an official value for a historical goal, they
  record it explicitly through a new write; the migration does not guess it.

## Consumer integration

`Goal` (and therefore `SQLiteRepository.get_goal`, `list_goals`,
`list_upcoming_race_goals`) exposes:

```python
goal.distance_m  # effective, legacy
goal.ascent_m  # effective, legacy
goal.official_distance_m  # caller-supplied official, may be None
goal.official_ascent_m  # caller-supplied official, may be None
goal.distance_source  # "official" | "gpx" | "legacy_unknown" | None
goal.ascent_source  # "official" | "gpx" | "legacy_unknown" | None
```

`get_race_course_analysis` consumes them as follows:

- `official_distance_m`/`official_ascent_m` are exposed as official whenever
  non-null, independently of `distance_source`/`ascent_source`. The source
  columns describe only the *effective* value. A goal whose effective value is
  `gpx` or `legacy_unknown` may still carry a valid official measurement: a
  caller can record one later through an explicit official write, and that
  value remains official even though the effective value's origin is
  unchanged. The response echoes them at the top level and as
  `course.official`, with `course.official_vs_derived` comparisons; a missing
  official metric is null and is never inferred.
- `distance_source`/`ascent_source` of `gpx` identify an effective value
  derived from a stored GPX; the response attributes it as `current_gpx` when
  the current stored route can explain it, `retained_gpx_history` when it was
  retained across a clear or an elevation-less replacement, and
  `gpx_unverifiable` when the current XML cannot be parsed far enough to
  attribute it. None is called official.
- `legacy_unknown` and `NULL` sources are reported as unknown *effective*
  provenance (`stored_*_attribution: "legacy_unknown"` or `"not_recorded"`). A
  stored effective value may still be compared, but not labeled official. This
  does not demote a non-null `official_*` value recorded after the migration.
- The legacy combined `stored_measurement_provenance:
  "unknown_not_official"` field remains on the response for compatibility. New
  consumers should use the separate official fields and the
  `stored_distance_attribution`/`stored_ascent_attribution` fields.
- The effective `distance_m`/`ascent_m` may disagree with the official record
  when a GPX override won; the response exposes both instead of choosing one
  silently.

Personal benchmarks use explicit race results, not the effective/official
fields alone: a confirmed result is included only for a goal whose stored
category is `running`. Legacy race goals with `category` null (or another
value) are intentionally excluded from confirmed running benchmarks; their
rows are not changed or guessed, and recording a clearly running category
through the supported goal interface is required to include them. A confirmed
distance is labeled official only when `official_distance_m` is non-null;
otherwise it is labeled `goal_effective_distance`. Within a nominal band the
best pace per kilometre is selected, not the shortest raw elapsed time;
non-finite computed pace is skipped. Retrospective
`expected_distance_m`/`expected_ascent_m` remain the legacy effective values,
and its embedded course object carries the official separation described above.

## Tests

- `tests/unit/test_goal_measurement_provenance.py` — creation/update precedence,
  independent official retention, zero-length GPX behavior, domain validation.
- `tests/integration/test_goal_measurement_provenance.py` — end-to-end create and
  update through `PlanningService` and `SQLiteRepository`, including official-only
  patches, clearing the GPX, elevation-less GPX persistence, retained
  previous-GPX ascent on replacement, and the create/update zero-length GPX
  asymmetry.
- `tests/integration/test_migration_v13.py` — populated v12 → v13 upgrade,
  unchanged effective values, NULL official values, `legacy_unknown` backfill,
  link preservation, constraint enforcement and idempotency.
- `tests/integration/test_mcp_performance_contract.py` — race-course official
  integration (independent distance/ascent), legacy-unknown non-promotion,
  retained prior-GPX ascent, cleared-GPX attribution, oversized-GPX reason and
  confirmed personal benchmarks.
