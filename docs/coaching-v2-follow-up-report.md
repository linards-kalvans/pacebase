# Coaching v2 stabilization follow-up

This documentation pass examines the current source against the 2026-12-03
follow-up review of commit `7d0eaa88491ff9ff8d3ffa6b0107280715d8d756`. It does
not independently establish when the implementation changes were made or
claim that the original concurrency risks occurred in production.

| Finding | Current evidence and remaining qualification |
|---|---|
| F1 | `planning_service.py` calls `update_goal_atomic` and `update_feeling_atomic`; `activity_feedback_service.py` calls `update_activity_feedback_atomic`. Profile and constraint writes check versions, including when a caller omits one. `tests/integration/test_planning_write_concurrency.py` contains disjoint-patch, deletion, archive, and conflict scenarios. Test presence is not a test result. |
| F2 | Sanitized local provenance outcome is unknown. This documentation pass did not inspect a live payload or verify actual local tool output. Generic HRV remains unqualified; `get_recovery_quality` and context `recovery_quality`, not legacy recovery, are authoritative. Do not infer HRV type, reference compatibility, or a personal range. Deployment acceptance remains open. |
| F3 | `server.py` registers `correct_completed_plan_workout` and `correct_archived_plan_workout`; the former permits only link, unlink and status operations, the latter only audited unlink. `planning_service.py` preserves previous snapshots and checks version and idempotency. `tests/integration/test_mcp_completed_plan_correction_contract.py` contains late-import, link-move, archival, snapshot, and conflict scenarios. |
| F4 | `workout_matching_service.py` emits `workout_input_truncated` and its matching warning; `server.py` returns the field. `tests/integration/test_mcp_workout_matching_contract.py` checks the flag and warning. Empty candidates cannot establish completeness after truncation. |
| F5 | `coaching_context_service.py` resolves occurrence evidence and scans at most 200 feedback records; `analytics/coaching_context.py` ranks dated occurrences before undated entries. `tests/integration/test_mcp_coaching_context_contract.py` covers occurrence labels and scan boundaries. Ranking is limited to the scan, and historical values and links are current. |
| F6 | Actual remote model token counts and latency remain unmeasured. The prior synthetic compact JSON measurements were 27,792 bytes daily, 68,114 weekly, 50,371 season, and 50,466 race; they exclude MCP transport and are neither token counts nor upper bounds. See the [earlier report](coaching-v2-stabilization-report.md#verification-evidence). |

Evidence here is source and test inspection only; no tests, migration,
backup/restore, live read-only smoke test, or model measurement were run in
this documentation pass. No live database write, deployment, merge, or commit
was performed. Contract details and limits are in the
[Phase 1](coaching-v2-phase-1-contracts.md),
[Phase 2](coaching-v2-phase-2-contracts.md), and
[Phase 2c](coaching-v2-phase-2c-contracts.md) references.

## v11 migration incident

During v11 implementation, full-suite CLI tests likely opened the repository's
default database and ran the v11 migration without the planned pre-upgrade
backup. This attribution is probable, not proven. The current live database
is at v11. The sync timer was paused during investigation, then resumed; the
subsequent sync service run reported success.

A post-upgrade online SQLite backup was created at
`/home/linards/pacebase-backups/20261204T110735/pacebase-post-v11.db`.
Its `integrity_check` returned `ok`, `foreign_key_check` reported no
violations, and service reads on an isolated copy succeeded. This backup is
not a pre-upgrade rollback.

Test isolation was hardened with a temporary working directory and environment
and tests-only guards. The full suite passed 1,001 tests with an explicit
temporary environment.
