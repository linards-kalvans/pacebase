# Coaching v2 Phase 2 contracts

This document describes the implementation of plan lifecycle,
revision, and activity feedback tools, not the entire
[Phase 2 proposal](proposals/coaching-v2/02-adaptive-planning.md).
The proposal is not itself an implemented API. MCP plan tools below are
registered when the server is constructed with a planning service; activity
feedback tools are registered when it is constructed with an activity feedback
service. Plan tools use local dates for plan scheduling and do not generate
training plans.

## Plan structure and lifecycle

The v2 hierarchy extends the existing plan store with optional blocks, weeks,
weekly targets, and scheduled or flexible workouts. Weeks are Monday-anchored;
multiple workouts can share a date. An undated workout must be flexible.
Targets and intensity fields may be null; missing values are not zero.
Workout statuses are `planned`, `completed`, `modified`, `skipped`, and
`cancelled`. These stored statuses alone do not establish an activity match or
an adherence result.

The following are MCP signatures; optional arguments show their defaults.
Plan responses use `schema_version: "2.0"`.

| Tool | Implemented behavior |
|---|---|
| `create_training_plan_v2(title, description=None, goal_ids=None, blocks=None, weeks=None)` | Creates a draft, not an active plan. Returns the full plan, stable IDs, version, revision metadata, and warnings. New blocks referenced by weeks use `block_index`. |
| `get_training_plan_v2(plan_id)` | Returns the full plan, including blocks, weeks, targets, workouts, goal IDs, and warnings. Legacy plans are readable. |
| `list_training_plans_v2(status=None, limit=50, offset=0)` | Returns summaries, optionally filtered by lifecycle status; limit is 1–100 and offset is nonnegative. |
| `update_training_plan_v2(plan_id, expected_version, patch)` | Applies a version-checked audited update. Omitted fields remain unchanged; explicit null clears an optional field. Structural replacement requires both `blocks` and `weeks` and preserves supplied valid IDs. Status changes use lifecycle tools. |
| `activate_training_plan(plan_id, expected_version, replace_active=False)` | Activates atomically. Another active plan causes a conflict unless replacement is explicitly requested, in which case it is archived in the same transaction. |
| `archive_training_plan(plan_id, expected_version)` | Archives without deleting the plan or its history. |
| `complete_training_plan(plan_id, expected_version)` | Completes an active audited plan with an atomic lifecycle revision. |
| `get_active_training_plan(as_of=None, include_weeks=False, week_limit=12)` | Returns a current active plan or null. Detail is bounded to 1–52 weeks; truncation is warned. A non-current date returns null and `historical_activation_unknown`, not a reconstructed historical active plan. |
| `get_planned_workouts(start, end, plan_id=None, status=None, limit=500)` | Returns workouts in an inclusive local-date range of at most 366 days, with limit 1–1000. Dated workouts match by date; undated flexible workouts match overlapping weeks and include `week_start`. |

At most one plan is active. The exposed lifecycle operations allow activation
from a legacy null status or draft, and archival from null, draft, active, or
completed. Completion requires an active audited plan; unaudited legacy plans
are rejected rather than silently completed without an audit. Stale and repeated
completion fail. Ordinary edits to completed and archived plans are rejected;
the narrowly scoped audited correction tools below are exceptions. Completed
plans may be archived. Completion is distinct from archival and replacement.
The active-plan response warns `no_active_plan` when absent; full plan reads
also warn for an empty plan or a legacy null lifecycle status.

## Auditable revisions

Revision responses use `schema_version: "1.0"`; a returned plan within a
revision result retains its own `"2.0"` schema version.

| Tool | Implemented behavior |
|---|---|
| `validate_plan_revision(plan_id, expected_version, changes)` | Dry run only. Returns `valid`, `errors`, `warnings`, normalized `operations`, `diff`, current and expected versions, and a proposed version when valid. Stale versions appear in errors; a missing plan is an error. |
| `revise_training_plan(plan_id, expected_version, changes, reason, actor=None, source=None, idempotency_key=None)` | Validates and atomically applies changes and an audit record. Returns the plan, revision metadata, diff, warnings, and `idempotent_replay`. Reason must be nonblank. |
| `correct_completed_plan_workout(plan_id, expected_version, operations, reason, actor=None, source=None, idempotency_key=None)` | Applies a narrowly scoped audited correction to a completed plan. |
| `correct_archived_plan_workout(plan_id, workout_id, expected_version, reason, actor=None, source=None, idempotency_key=None)` | Audited unlink of one workout on an archived plan. |
| `list_plan_revisions(plan_id, limit=50, offset=0)` | Returns revision metadata and diffs newest first, without snapshots; limit is 1–100 and offset is nonnegative. |
| `get_plan_revision(plan_id, revision)` | Returns one revision with its complete snapshot and diff. |

`changes` accepts a single operation object, a list of operation objects, an
object with an `operations` list, or direct plan fields (`title`, `description`,
`goal_ids`, `blocks`, `weeks`). Canonical operations are `update_plan`,
`replace_structure`, `reschedule_workout`, `replace_workout`, `update_workout`,
`correct_completed_workout`, `insert_workout`, `cancel_workout`,
`delete_workout`, `update_week`, `insert_week`, `delete_week`, `update_target`,
`insert_target`, `delete_target`, `link_workout_activity`,
`unlink_workout_activity`, and `update_workout_status`. Operations validate IDs and structure;
completed workouts require the explicit correction operation rather than
ordinary mutation or removal. Availability conflicts may produce advisory
warnings.

Validation does not reserve a version. Apply rechecks the expected version
transactionally; invalid or stale writes do not partially commit. Reusing an
idempotency key for the same plan and same request returns the original revision,
including its historical plan snapshot; changing the request under that key is
rejected. The request fingerprint includes the expected version, changes,
reason, actor, and source. Clients should retain the original request for retries.

Each revision records the resulting complete snapshot, diff, reason, timestamp,
base and resulting versions, optional actor/source and idempotency key, and
warnings. New v2 plans start audited at version 0 with creation revision 1;
version and revision are therefore distinct counters. Lifecycle changes on
audited plans are recorded too, including replacement archival of an active
plan. `update_training_plan_v2` delegates to the revision path with a
system-provided reason and actor.

Completed-plan correction accepts an operations list containing only
`link_workout_activity`, `unlink_workout_activity`, or `update_workout_status`.
It can link a late import or move a mistaken link by unlinking and linking in
the same revision. Existing link and status validation still applies; an
existing link cannot simply be overwritten and linked activities must exist.
Structural and lifecycle changes remain prohibited, and the plan stays
completed. Archived-plan correction only unlinks the specified workout: it
sets the workout to `planned` and clears its completion method; the plan
remains archived. It cannot link another activity or independently change
status. Both paths require a nonblank reason, check the plan version, write an
audit revision, and preserve all prior snapshots. The standard idempotency
rules apply; a completed-plan correction replay can return its original
snapshot even after archival. Global activity-link uniqueness still applies.

### Example: create, activate, validate, and apply

The following is pseudocode for MCP calls; `call` represents the client's
tool invocation and returns its structured result. Use returned IDs and
versions rather than assuming their values. The dates are illustrative.

```python
plan = call(
    "create_training_plan_v2",
    {
        "title": "Autumn build",
        "weeks": [
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "run_distance", "unit": "m", "min": 30000, "max": 35000}],
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "running",
                        "workout_type": "easy",
                        "duration_min_s": 2400,
                    }
                ],
            }
        ],
    },
)
workout_id = plan["weeks"][0]["workouts"][0]["id"]
active = call(
    "activate_training_plan", {"plan_id": plan["id"], "expected_version": plan["version"]}
)
changes = {
    "operations": [
        {"op": "reschedule_workout", "workout_id": workout_id, "scheduled_date": "2026-12-09"}
    ]
}
check = call(
    "validate_plan_revision",
    {"plan_id": plan["id"], "expected_version": active["version"], "changes": changes},
)
if check["valid"]:
    result = call(
        "revise_training_plan",
        {
            "plan_id": plan["id"],
            "expected_version": active["version"],
            "changes": changes,
            "reason": "Move easy run",
            "idempotency_key": "move-easy-1",
        },
    )
```

Activation increments the version; validation does not reserve it. If another
write intervenes, reload the plan and validate again before applying.

To complete an active audited plan, send the ID and current version returned
by the server:

```json
{"name":"complete_training_plan","arguments":{"plan_id":1,"expected_version":2}}
```

The structured result is a full schema `2.0` plan. For example, its fields
include the following (other plan fields are omitted here):

```json
{"schema_version":"2.0","id":1,"status":"completed","version":3}
```

IDs and versions are illustrative; read the actual returned values. Inspect
revision history with `list_plan_revisions` or `get_plan_revision`.

## Activity feedback

Activity feedback is local athlete/client-authored state, stored separately from
imported activities, provider exertion, and subjective-feeling records. It uses
`schema_version: "1.0"`. These tools are registered only when the server is
constructed with an activity feedback service; the CLI runtime supplies one.

| Tool | Implemented behavior |
|---|---|
| `record_activity_feedback(activity_source=None, external_activity_id=None, planned_workout_id=None, untracked=False, session_rpe=None, perceived_difficulty=None, enjoyment=None, discomfort_notes=None, notes=None, idempotency_key=None)` | Records one observation for a stable activity identity `(activity_source, external_activity_id)`, or explicitly for an untracked planned workout (`untracked=True` with `planned_workout_id`, no activity identity). At least one observation is required. Provider exertion is untouched. Returns the record with link evidence. |
| `update_activity_feedback(feedback_id, patch)` | Applies explicit-null clears to `session_rpe`, `perceived_difficulty`, `enjoyment`, `discomfort_notes`, `notes`, or `planned_workout_id`. Omitted keys keep their value. The result must still contain an observation. Identity and untracked mode are immutable. |
| `get_activity_feedback(feedback_id)` | Returns one record, or an error when absent. |
| `list_activity_feedback(activity_source=None, external_activity_id=None, planned_workout_id=None, limit=50, offset=0)` | Returns records newest first; `limit` is 1–100 and `offset` is nonnegative. |

`session_rpe` is a whole-number 0–10 scale. Documented anchors: 0 = rest, 1–2 =
very light, 3–4 = light/conversational, 5–6 = moderate, 7–8 = hard, 9 = very
hard, 10 = maximal. `perceived_difficulty` and `enjoyment` are optional 1–5
integer scales; higher difficulty means harder, higher enjoyment means more
pleasant. `discomfort_notes` and `notes` are free text and are never converted
into invented scores. Any single observation or non-blank note is sufficient;
notes-only records are valid.

Each response includes `recorded_activity_found`, `planned_workout_found`, and
`provider_perceived_effort`. Provider exertion (`activities.perceived_effort`)
is never read into or overwritten by the local record. Feedback is keyed by
provider identity, not an internal activity row, so reimports preserve it;
feedback may also refer to an activity that has not been imported yet, and both
link flags make missing references explicit rather than deleting the record.
At most one record exists per recorded activity and per untracked planned
workout. The planned-workout link is mutable and is validated against existing
workouts only when it changes; an unchanged link whose workout was deleted
elsewhere does not block corrections. Duplicate-link updates are rejected
without partial mutation, and SQLite integrity failures are translated to
conflicts.

`record_activity_feedback` accepts an optional client idempotency key. A retry
with the same key and request returns the original row; a different request
under that key is a conflict. Validation, uniqueness checks, the write, and the
idempotency ledger entry commit atomically. There is no feedback delete tool;
use explicit clears to remove optional values.

Feedback patches are merged with the latest record within one write transaction;
concurrent disjoint patches do not overwrite each other. The public update
signature has no expected-version argument.

For example, `record_activity_feedback` accepts
`{"activity_source":"intervals","external_activity_id":"run-1","session_rpe":5,"idempotency_key":"run-1-feedback"}`.
The activity identity is illustrative and need not already be imported. Update
the returned record with `update_activity_feedback` using
`{"feedback_id": <id>, "patch": {"session_rpe": 6, "notes": "Felt steady"}}`.

## Retention, migration, and compatibility

SQLite schema v7 extends the existing hierarchy. Legacy target IDs and values
are copied into the extended target table. Existing plans retain null lifecycle
status, version 0, and structure version 1; migration chooses no active plan
and invents no workout dates or completions. Schema v8 adds the revision log;
preexisting plans start with `audited = false` and `current_revision = 0`.
Schema v9 adds the separate `activity_feedback` and
`activity_feedback_idempotency` tables without modifying activity, plan, or
feeling rows; no feedback records are fabricated.
Schema v10 adds nullable activity identity, link method, linked timestamp, and
completion method columns to planned workouts, plus an identity index and a
partial unique index. Existing workouts acquire no invented links or
completions. Schema v11 repairs the dataset attempt failure column: databases
that carry the legacy `dataset_sync_attempts.error_summary` column are renamed
to `error_reason` with stored values kept, databases that already have
`error_reason` are unchanged, and a database with both columns or neither
fails startup with its schema and `user_version` untouched. Column names use
SQLite's ASCII-only case folding, so non-ASCII lookalikes stay distinct. Each
migration and its `user_version` update commit atomically.
The migration code does not create a backup: make a consistent SQLite backup
before upgrading, and verify it independently. Archival and revision snapshots
are not backups.
For a WAL-safe snapshot and verification procedure, see the
[README backup instructions](../README.md#sqlite-backup-restore-and-reimport).
To roll back, stop all writers and restore a verified pre-upgrade snapshot with
the previous application version; no downgrade migration is provided, and
writes made after the snapshot are lost.
No earlier revisions are fabricated. Once a legacy plan is revised, subsequent
history starts from that revision; its earlier states are not reconstructed.
Lifecycle changes on unaudited plans do not create audit records.

Revision rows are retained with their parent plan; no expiry or pruning policy
is implemented. Archival retains structure and revisions. The database foreign
key cascades revision deletion if the parent is deleted; retention is not a
backup or protection against direct database modification. Legacy hard deletion
is destructive. The legacy update and delete paths reject v2 structure plans;
repository guards also reject bypassing history or deleting audited plans.
Use v2 reads for the extended structure and archive rather than delete for
history-preserving lifecycle management.

Connection-level locking serializes repository reads with writes and prevents
overlapping transactions on the shared connection. Write transactions use
`BEGIN IMMEDIATE`, rollback on failure or cancellation, and recheck relevant
version and lifecycle guards inside the transaction. Migrations likewise take
the write lock and re-read `user_version` per step, reject newer unsupported
schemas, and roll back interrupted steps. A five-second SQLite busy timeout
allows concurrent processes to wait; it does not replace a backup.

## Matching, adherence, and context

The matching service registers these MCP tools when supplied to the server:

| Tool | Implemented behavior |
|---|---|
| `find_workout_activity_matches(start, end, plan_id=None, limit=200)` | Returns evidence-only candidates, never automatic links or scores. Dates are inclusive athlete-local dates, at most 366 days; limit is 1–500. |
| `link_workout_activity(workout_id, activity_source, external_activity_id, expected_version, reason=None, link_method="explicit", status="completed", actor=None, source=None, idempotency_key=None)` | Links an existing recorded activity through an audited revision. Explicit or manual links can complete or modify; suggested links must remain planned. |
| `unlink_workout_activity(workout_id, expected_version, reason=None, actor=None, source=None, idempotency_key=None)` | Clears the link and returns the workout to planned through an audited revision. |
| `update_workout_status(workout_id, status, expected_version, reason=None, untracked=False, actor=None, source=None, idempotency_key=None)` | Audited explicit status change; completion or modification without a link requires `untracked=True`. |

Matching considers up to 1,000 workouts and 1,000 activity rows. Dated workout
windows span the scheduled date plus or minus one day, clipped to the request;
undated workouts use their assigned week. Cancelled and rest workouts are
excluded. `truncated` and `candidate_limit_truncated` indicate candidate-limit
truncation; `activity_truncated` and warning `activity_candidate_rows_truncated`
indicate the activity-row cap. `workout_input_truncated` is a boolean, with
warning `workout_input_truncated` when the workout input exceeds 1,000.
An empty candidate list does not prove that no possible matches exist when
any input or output was truncated. Candidate evidence
includes date, category, duration, distance, and existing-link information.

The `(activity_source, external_activity_id)` link is globally unique across
plans, including archived plans and historical rows. Unlink the existing workout
before linking that identity elsewhere. Reimports retain the identity. Link and
status responses include the resulting workout, plan version, revision metadata,
diff, warnings, and replay flag, but not the revision snapshot. Retrieve the
snapshot with `get_plan_revision`; prior snapshots remain historical evidence
even after a later unlink.

`get_plan_adherence(plan_id, start, end, revision=None, as_of=None)` is
registered when an adherence service is supplied. Its inclusive local-date
window is limited to 366 days. It compares the live plan or selected immutable
revision against revision 1 when available; missing revision 1 produces
`original_plan_revision_unavailable`, not a fabricated baseline. Activities
are current stored data for the requested window even when a plan revision is
selected. Future and unresolved same-day workouts are pending; overdue
unresolved workouts are unknown, not automatically skipped. Manual untracked
completions do not invent recorded metrics. Rest and cancelled workouts are
separate from training totals. Aggregates use min/max midpoint estimates for
planned values and preserve missing metric counts. Weekly target exact actuals
require complete provider coverage and no affected-week manual-untracked
uncertainty; observed values remain separately available. Selected-plan
workout classifications are not necessarily historical as-of classifications.

`get_coaching_context` is implemented as a separate read-only composition;
its exact scopes, omissions and historical limitations are documented in
[Phase 2c contracts](coaching-v2-phase-2c-contracts.md). Activity feedback
remains separate from subjective feelings. The additive
`assess_session_load_v2` projection is documented there as well.
