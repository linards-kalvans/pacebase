# Pacebase agent guide

## Mission and boundary

Pacebase is vendor-neutral personal-fitness ingestion and data-serving platform.

```text
Intervals.icu → raw payloads + normalized SQLite → deterministic analytics → MCP stdio
```

This repo must know nothing about any particular AI agent. Do not add agent prompts, memory, conversation state, agent scheduling, notifications, coaching policy, or agent-specific MCP tools. Consumers interact only through stable fitness-domain MCP contracts.

## MVP scope

- One source: Intervals.icu.
- Historical bootstrap and incremental sync through `pacebase sync`; external scheduler owns timing.
- Persist activities, run-only HR/pace streams, daily wellness, raw payloads, and sync state.
- Serve local stdio MCP reads for activities, wellness, training summary, and recovery status.
- Install a user-level systemd timer via `pacebase install-systemd` (30m interval, no catch-up).
- Python 3.14+, Linux-first. Use `uv`, `pytest`, `ruff`, and `mypy`.

Out: other providers/import formats; plans, goals, and feedback; HTTP/auth; REST/GraphQL/UI/SDK; medical claims or advice.

## Architecture rules

Use ports-and-adapters layered monolith:

```text
domain ← analytics ← application services ← adapters
                                           (Intervals, SQLite, CLI, FastMCP)
```

- Domain entities and protocol interfaces have no framework, HTTP, or SQL imports.
- Analytics use domain data and repository protocols only.
- Source, SQLite, CLI, and MCP details remain adapter concerns.
- MCP validates/translates only. Never place SQL or analytics calculations in MCP tools.
- Do not add queues, microservices, generic plugin systems, or materialized analytics unless approved.

## Data correctness

- Normalized identity is `(source, external_id)`; upserts must be idempotent.
- Retain original provider JSON with provenance before or with projection writes. Raw history is immutable.
- Store run streams only for running activities.
- Athlete configured IANA timezone defines daily wellness and date-window boundaries. Preserve source timestamps.
- Missing provider metrics remain `NULL`/optional; never default them to zero.
- Sync cursor advances only after successful page persistence. Failed provider-wide syncs never advance it.
- Derived metrics calculate deterministically from stored data. Report missing or insufficient data explicitly.

## Security and safety

- Read credentials from environment; optional local `.env` is ignored. Never commit, print, or return secrets.
- Redact secrets from logs and errors.
- Recovery interfaces return measurements, baselines, deviations, calculation methods, and missingness only. No diagnosis, injury prediction, medical claim, or training prescription.

## Quality

- Keep tests offline and deterministic. Use provider fixtures, never live Intervals credentials.
- Cover normalization, idempotency, revisions, cursor failure safety, timezones, missing wellness, run streams, analytics, and MCP contracts.
- Preserve normal MCP-read target: under one second against 10,000 activities after sync.
- Do not change public MCP response fields or schema version without explicit contract review.

## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

When the user types `/graphify`, use installed graphify skill or instructions before anything else.

Rules:
- For codebase questions, first run `graphify query "<question>"` when `graphify-out/graph.json` exists. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts.
- Dirty `graphify-out/` files are expected after hooks or incremental updates; do not skip graphify because they are dirty.
- If `graphify-out/wiki/index.md` exists, use it for broad navigation before raw source browsing.
- Read `graphify-out/GRAPH_REPORT.md` only for broad architecture review or when query/path/explain lack context.
- After modifying code, run `graphify update .` to keep graph current.
