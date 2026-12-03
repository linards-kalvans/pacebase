# Coaching v2 Phase 1–2 stabilization report

## Scope and evidence

This report addresses findings 1–9 in the [Phase 1 and 2 review](https://github.com/linards-kalvans/pacebase/compare/master...coaching-v2-phase-1) of commit `d5b6da5a9d938082443b13afc25af174075f3760`. The original review was a static assessment; it did not independently run tests or reproduce the concurrency risk. The corrective assessment below is based on the current source, contracts, and the verification results supplied for this stabilization pass. It does not establish that a live installation has been upgraded or validated.

## Findings and corrections

1. **Recovery quality and freshness — confirmed.** The reviewed context omitted dedicated recovery and data quality. The current context composes both alongside the legacy recovery section. Per-metric freshness, baseline sufficiency and HRV type evidence are exposed; operational sync metadata is explicitly current rather than historical. Missing services or expected quality-data errors are reported rather than silently presented as complete data. See [context contracts](coaching-v2-phase-2c-contracts.md#aggregated-context).
2. **HRV provenance — confirmed and qualified.** Explicit Intervals `hrvSDNN`/`hrv_sdnn` fields map to SDNN, while generic `hrv` remains unknown. Unknown-type observations remain visible, but quality baselines, deviations and reference comparisons are withheld; typed comparisons require compatible measurement type, unit and reference kind. No athlete baseline is hardcoded and no proprietary range is inferred. Provider documentation and discussion do not establish the type of every generic HRV value or the provenance of a particular athlete's data: no real personal payload was verified. See [HRV contracts](coaching-v2-phase-1-contracts.md) and the [Intervals.icu API documentation](https://intervals.icu/api/v1/docs) and [provider forum](https://forum.intervals.icu/).
3. **Shared SQLite transactions — risk confirmed by inspection, not reproduced as an original failure.** Repository access now uses connection-level locking, with write transactions using `BEGIN IMMEDIATE`, rollback on failure or cancellation, and version and lifecycle checks inside the transaction. Cross-service concurrent-write, rollback and read-isolation coverage exists in [test_sqlite_write_concurrency.py](../tests/integration/test_sqlite_write_concurrency.py). This addresses the identified hazard; it does not prove that the original implementation had caused a production incident.
4. **Race readiness applicability and elevation — confirmed.** Unknown ascent is no longer treated as zero. Readiness requires a current-day assessment, eligible running/trail race, positive distance and known ascent; inapplicable or unavailable cases have reasons, and unknown or mixed terrain carries caveats. The result is a heuristic evidence assessment, not a calibrated probability. The underlying service also rejects same-day races. See [race context](coaching-v2-phase-2c-contracts.md#aggregated-context).
5. **Silent truncation and upcoming races — confirmed, with remaining qualifications.** Upcoming races are queried independently in date/ID order and an extra result detects truncation. Other bounded lists and matching candidates expose relevant truncation indicators, but not every list has an exhaustive indicator: some queries request their cap directly, so a false flag does not prove completeness. See [context limits](coaching-v2-phase-2c-contracts.md#aggregated-context) and [matching contracts](coaching-v2-phase-2-contracts.md#matching-adherence-and-context).
6. **Goal applicability and progress — confirmed.** Daily and weekly context includes bounded volume and consistency goal progress, effective dates, applicability and coverage qualifiers; current, future and expired goals are distinguished. The progress scan is bounded and may itself be truncated. Active goals are current-known state, not reconstructed historical state.
7. **Plan completion — confirmed.** `complete_training_plan(plan_id, expected_version)` performs a version-checked, audited lifecycle transition for an active audited plan. Completion differs from archival and supersession; stale or repeated completion fails. Legacy unaudited plans cannot be completed without an audit. Completed plans cannot be edited, including late workout corrections; they may be archived. Consumers must record necessary corrections before completion rather than assume a post-completion modification path. See [lifecycle contracts](coaching-v2-phase-2-contracts.md#plan-structure-and-lifecycle).
8. **Activity feedback in context — confirmed.** Context includes up to five recent activity-linked feedback records, including available effort, discomfort and notes, distinct from daily feelings and provider effort. It scans at most 200 records and reports incomplete scanning. Historical requests exclude records created after the local end of the requested date, but later edits and links are current stored values, not historical versions; this is not a point-in-time reconstruction.
9. **Concurrent migrations — confirmed as a startup race risk; original failure not independently reproduced.** Each migration obtains the SQLite write lock, rechecks `user_version`, atomically commits its schema and version, and rejects unsupported newer schemas. Concurrent-startup and interruption cases are covered in [test_migration_concurrency.py](../tests/integration/test_migration_concurrency.py). Earlier successfully committed migration steps remain applied if a later step fails.

## Verification evidence

The following results were supplied for the corrective pass; this documentation-only report did not independently rerun them.

| Exact command | Reported result |
|---|---|
| `.venv/bin/python -m pytest -o addopts= -q` | 943 passed |
| `.venv/bin/ruff format --check .` | Passed |
| `.venv/bin/ruff check .` | Passed |
| `.venv/bin/mypy src` | Passed |
| `.venv/bin/python tests/measure_coaching_context_payload.py` | Compact JSON payload measurements below |

The measurement fixture contains **313 synthetic activities, 366 wellness records and 168 workouts**:

| Context scope | Compact payload bytes |
|---|---:|
| Daily | 27792 |
| Weekly | 68114 |
| Season | 50371 |
| Race | 50466 |

These are serialized context payload sizes, excluding the MCP protocol/transport envelope. They are representative synthetic measurements, not guaranteed maximums or live-athlete measurements. The [measurement script](../tests/measure_coaching_context_payload.py) defines the fixture and serialization.

Backup and restore were tested only on an isolated database. No live athlete database was modified or validated, and no deployment or running production MCP interface was verified. Make and independently verify a consistent backup before upgrading; rollback requires restoring the pre-upgrade backup and loses later writes. See [backup, restore and reimport](../README.md#sqlite-backup-restore-and-reimport). Local coaching state is not reconstructed by a fresh provider import.

## MCP integration examples and references

The following request and structured-result excerpt are representative, not a complete response:

```json
{"name":"get_coaching_context","arguments":{"scope":"daily"}}
```

```json
{
  "schema_version": "1.0",
  "scope": "daily",
  "activity_feedback": {"recent": [], "recent_truncated": false},
  "goals": {"active": [], "active_truncated": false, "upcoming_races": [], "upcoming_races_truncated": false, "progress": [], "progress_truncated": false}
}
```

The full result also includes quality, training, plan and diagnostic sections; empty lists do not establish provider coverage. The [context examples and historical limitations](coaching-v2-phase-2c-contracts.md#aggregated-context) describe the full contract. The [plan workflow example](coaching-v2-phase-2-contracts.md#example-create-activate-validate-and-apply) covers create, activate, validate, revise and complete, including request and response fragments. Use returned IDs and versions rather than the example values.

Further details: [Phase 1 contracts](coaching-v2-phase-1-contracts.md), [Phase 2 contracts](coaching-v2-phase-2-contracts.md), and [Phase 2C contracts](coaching-v2-phase-2c-contracts.md). Historical context and adherence are not complete point-in-time snapshots: profile, active goals, plan state, activity values, and feedback edits have the specific limitations described in those contracts.
