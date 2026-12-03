# Pacebase development — agent handoff

## Copy/paste prompt

You are the senior Python engineer responsible for extending Pacebase (`linards-kalvans/pacebase`) into a persistent, agent-independent coaching data platform. Hermes is the first consumer, but the platform must remain independent of Hermes, any LLM and any scheduling or notification system.

Read `AGENTS.md`, `README.md`, `docs/high-level-architecture.md`, the existing domain, ports, services, SQLite migrations, MCP contracts and tests before editing. Read the three accompanying specification files in order:

1. `01-foundations.md` — correctness, data quality, historical summaries, durable coaching state, athlete profile, goals and feedback.
2. `02-adaptive-planning.md` — structured plans and workouts, revisions, adherence and coaching context.
3. `03-performance-and-race-analytics.md` — activity and fitness analytics, race preparation and optional future work.

These are product requirements and proposed contracts, not a command to implement speculative schemas verbatim. Reconcile them against the actual checked-out branch. Reuse existing code and abstractions; do not introduce a parallel planning implementation or recreate already-working functionality. Where a proposal differs from an established repository convention, follow the convention unless it materially compromises the requirement; document the decision.

### Execution mode

Start with Phase 1 only. First produce a short implementation plan identifying the current state, proposed migrations and compatibility strategy, files likely to change, test coverage and any blocking product decisions. Then implement Phase 1 in small reviewable increments. Do not start Phase 2 or Phase 3 until I explicitly authorize it. If a Phase 1 task is blocked by a genuine product decision, state the blocker and continue independent work. Do not invent athlete data or silently change existing data semantics.

### Non-negotiable constraints

- Preserve the existing source → normalization → repository → application/analytics → MCP architecture, SQLite default and repository/port abstractions.
- Keep calculations, validation, provenance and state transitions deterministic and unit-testable. Pacebase must not call an LLM or choose a training prescription; the coaching agent interprets data and proposes plans.
- Retain the existing eight analytical and fifteen planning tools wherever practical. Additive changes are preferred; incompatible changes require explicit contract/schema versioning, a migration path and documentation. Do not infer the deployed server's capabilities from the repository alone.
- No Garmin/Intervals.icu workout write-back, new database engine, UI, vector store, new agent framework, Hermes skill changes or scheduler in this work.
- Treat imported measurements and locally authored coaching data separately. Never silently discard goals, plans, feedback, constraints or revisions when reimporting observations.
- Use athlete-local dates, explicit SI units, timezone-aware timestamps, nullable unknown values and deterministic as-of semantics. Never treat missing values as zero or fabricate sensor or subjective data.
- Validate MCP writes, make retries safe where possible and keep destructive operations explicit. Do not expose personal data in logs, examples, fixtures or repository commits. Preserve the existing local deployment/security boundary.
- Avoid medical diagnoses, injury-risk scores or uncalibrated probability claims. Return evidence, coverage, assumptions and limitations.
- Use the repository's existing dependency management, style, test commands and CI conventions. Add focused tests and regression fixtures; avoid unrelated refactors.

### Definition of done for each authorized phase

1. All applicable unit, integration, migration and MCP contract tests pass, or report exactly which could not be run and why.
2. New and modified behavior has deterministic tests, including edge cases and backwards compatibility.
3. Existing SQLite databases can be upgraded without losing local coaching records; test upgrade from the current schema with populated data.
4. README and relevant architecture/contract docs accurately describe real tool signatures, units, date bounds, examples, missingness and deployment implications.
5. Report files changed, migration and rollout instructions, validation results, compatibility notes, unresolved decisions and remaining scope. Do not claim tests were run if they were not.

No production deployment, destructive reset or push to a remote branch unless separately authorized. Follow the repository's working-tree and commit conventions.

## Product intent

The resulting platform should enable a separate agent to answer:

- What should I train today, given my goal, recent load, recovery, preferences and time available?
- What is my current weekly/monthly running target and how am I progressing?
- What competitions are upcoming and which one is the priority?
- How should my next week or training block be structured?
- How did my last workout go, and how should the rest of the week change?
- Am I improving over months, and what training patterns appear to work for me?

The platform stores and returns the evidence and explicit decisions; the agent makes the coaching recommendation. Goals are aspirations, plans are intended training, observations are completed activities and feedback. They must never be conflated.

## Suggested delivery sequence

| Phase | Deliverable | Gate |
|---|---|---|
| 1A | Correctness, freshness and protection of local data | Regression and migration tests |
| 1B | Calendar history and historical athlete summary | Date/coverage contract tests |
| 1C | Athlete profile, constraints, general goals and partial feedback | CRUD, validation and compatibility tests |
| 2A | Weekly targets, scheduled workouts and plan lifecycle | Existing plan migration and new contract tests |
| 2B | Revision history, workout matching and adherence | Auditability and concurrency tests |
| 2C | Compact aggregated coaching context | End-to-end daily/weekly coaching scenarios |
| 3A | Workout analysis, intensity distribution and performance trends | Synthetic data and coverage tests |
| 3B | Race route analysis and retrospectives | Route and race-specific evidence tests |
| 3C | Historical training-response exploration | Optional, subject to sufficient data |

Do not treat 3C as a prerequisite for practical daily coaching. The first two phases are the minimum useful adaptive-coaching foundation.

## Review baseline

The requirements are based on a static review of the `master` branch and Hermes running-coach v1.3 export on 2026-12-02. The review found eight analytical MCP tools and fifteen optional planning tools, with SQLite v2 tables for race goals, plans/weeks/targets and subjective feelings. No tests were executed in that review, and no running database or live MCP deployment was inspected. Verify everything against your checkout; some findings may already have been fixed.
