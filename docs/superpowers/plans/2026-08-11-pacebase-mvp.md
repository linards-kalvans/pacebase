# Pacebase MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver local Intervals.icu ingestion, durable normalized SQLite history, deterministic fitness analytics, and stable FastMCP stdio reads.

**Architecture:** Build one asynchronous ports-and-adapters monolith. Domain entities, protocols, analytics, and application services have no FastMCP, HTTP, or SQLite imports. Intervals, SQLite, CLI, and MCP are adapters. Each sync page persists raw provider entities and normalized projections within one transaction before its cursor advances.

**Tech Stack:** Python 3.14+, `uv`, FastMCP 3.2+, `httpx`, `aiosqlite`, `python-dotenv`, `pytest`, `pytest-asyncio`, `respx`, `ruff`, `mypy`.

---

## 1. Locked decisions

### Runtime flow

```text
cron/systemd timer
       │
       └─→ pacebase sync
                │
IntervalsAdapter → SyncService → SQLite repositories
                                  │
                              raw JSON + projections

MCP client → `pacebase serve` → FastMCP stdio → QueryService → analytics/repositories
```

### Package layout

```text
src/pacebase/
├── analytics/       # Pure deterministic calculations
├── application/     # SyncService and QueryService
├── config.py        # Environment and .env configuration
├── domain/          # Frozen dataclasses and public result models
├── ports/           # Protocol interfaces; no adapters imported
└── adapters/
    ├── intervals/   # HTTP, retries, provider-to-domain mapping
    ├── sqlite/      # migrations, connection, repository implementations
    └── mcp/         # FastMCP tool registration only
```

### External contracts

- The Intervals adapter uses personal API-key authentication, configured only through `INTERVALS_API_KEY`.
- It reads current API paths and field names from official OpenAPI documentation before implementation: https://intervals.icu/api/v1/docs
- Activity identity is exactly `(source, external_id)`; source value is `intervals`.
- `activity_streams` contains only `hr` and `pace` samples for activities normalized as `run`.
- All public MCP output dataclasses contain `schema_version="1.0"`, requested/query period, and explicit `None` for unavailable measurements.
- `get_recovery_status` exposes measurements, baselines, deviations, method, sample count, and insufficient-data state. It never returns a diagnosis, risk score, or prescription.

## 2. File-by-file delivery map

| File | Responsibility |
|---|---|
| `pyproject.toml`, `.gitignore`, `.env.example` | Python project metadata, tools, safe configuration template |
| `src/pacebase/config.py` | Load and validate environment configuration without printing secrets |
| `src/pacebase/domain/*.py` | Framework-free normalized entities, result models, errors |
| `src/pacebase/ports/*.py` | Source and repository protocols |
| `src/pacebase/adapters/sqlite/schema.py` | Versioned initial schema, indexes, atomic migration application |
| `src/pacebase/adapters/sqlite/repositories.py` | SQLite implementations of all storage protocols |
| `src/pacebase/adapters/intervals/client.py` | Retrying authenticated HTTP client, redacted errors |
| `src/pacebase/adapters/intervals/mapper.py` | Provider payload validation and normalization |
| `src/pacebase/application/sync_service.py` | Bootstrap/incremental orchestration, per-page transaction, checkpoint safety |
| `src/pacebase/analytics/*.py` | Volume, recovery, and pace/HR calculations |
| `src/pacebase/application/query_service.py` | MCP-independent read use cases and response construction |
| `src/pacebase/adapters/mcp/server.py` | Five typed FastMCP tool registrations over stdio |
| `src/pacebase/cli.py` | `sync` and `serve` process entry points |
| `tests/conftest.py`, `tests/factories.py`, `tests/` | Offline fixtures, normalized test-data factories, unit, integration, contract, and performance tests |

## 3. Test strategy

- **Framework:** `pytest` with `pytest-asyncio` in strict mode. Mark every async test with `@pytest.mark.asyncio`. Use a temporary SQLite file, not production paths.
- **Unit tests:** domain normalization decisions, calendar bounds, idempotency decisions, retry classification, volume/recovery/efficiency math, and response missingness.
- **Integration tests:** initial migration, raw plus normalized persistence, transaction rollback, page checkpoint behavior, and full fixture sync using fake source adapter.
- **Contract tests:** direct invocation of registered FastMCP tool callables; assert exact model fields and absence of agent/medical language.
- **Performance test:** seed 10,000 activities and time each normal query service call. Use `time.perf_counter`; threshold is strictly `< 1.0` second on CI target hardware. This test does not call FastMCP or network.
- **Do not test:** live Intervals credentials, cron/systemd scheduling, FastMCP internals, `httpx` internals, or SQLite engine behavior.

## 4. Acceptance matrix

| Unit | Verifiable acceptance criterion |
|---|---|
| Configuration | Missing required API key/timezone/path produces safe `ConfigurationError`; no exception contains key value. |
| Schema/repositories | Migrations create six tables and required indexes; raw history remains append-only; projection upserts are unique by source/external ID. |
| Intervals adapter | Reads activities, wellness, and run streams from fixtures; retries only transport, 429, and 5xx failures; other 4xx errors fail immediately. |
| Sync | Bootstrap writes raw and normalized activity/wellness data. Same page rerun creates no duplicate projection. Failed provider-wide page retains old cursor. Bad item causes partial failure, non-zero CLI outcome, and raw retention. |
| Analytics | Return correct 7/28-day metrics, 28-day baseline/deviation, qualifying-run pace/HR slope, and explicit insufficient-data result. |
| MCP | Exactly five MVP reads accept validated input and return schema versioned structured facts. |
| Performance | All standard reads complete below one second on 10,000 stored activities. |

## 5. Implementation tasks

### Task 1: Bootstrap package and safe configuration

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `.env.example`, `src/pacebase/__init__.py`, `src/pacebase/config.py`
- Create: `tests/unit/test_config.py`

- [ ] **Step 1: Write failing configuration tests**

```python
def test_load_settings_rejects_missing_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INTERVALS_API_KEY", raising=False)
    with pytest.raises(ConfigurationError, match="INTERVALS_API_KEY"):
        load_settings()


def test_load_settings_reads_optional_dotenv_and_never_formats_secret(tmp_path: Path) -> None:
    settings = load_settings(
        env={"INTERVALS_API_KEY": "secret", "PACEBASE_TIMEZONE": "Europe/Riga"}
    )
    assert settings.timezone == ZoneInfo("Europe/Riga")
    assert "secret" not in repr(settings)
```

- [ ] **Step 2: Run red test**

Run: `uv run pytest tests/unit/test_config.py -q`  
Expected: FAIL because package/configuration symbols do not exist.

- [ ] **Step 3: Add minimal project and settings implementation**

Use `requires-python = ">=3.14"`; runtime dependencies are `aiosqlite`, `fastmcp>=3.2`, `httpx`, `python-dotenv`; development dependencies are `mypy`, `pytest`, `pytest-asyncio`, `respx`, and `ruff`. Configure `src` package discovery, `pacebase = "pacebase.cli:main"`, ruff line length 100, and pytest async mode `strict`.

Implement this public settings shape:

```python
@dataclass(frozen=True, repr=False)
class Settings:
    intervals_api_key: str
    intervals_api_base_url: str
    database_path: Path
    timezone: ZoneInfo
    log_level: str


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    raise NotImplementedError
```

`load_settings` calls `load_dotenv()` once, reads supplied `env` when tests pass it, requires non-empty API key, validates `ZoneInfo`, defaults base URL to `https://intervals.icu/api/v1`, database path to `./pacebase.db`, and log level to `INFO`. Add `.env`, `*.db`, `.venv/`, `__pycache__/`, `.pytest_cache/`, and `.mypy_cache/` to `.gitignore`; `.env.example` contains names only, never real values.

- [ ] **Step 4: Verify test, style, and type checks**

Run: `uv run pytest tests/unit/test_config.py -q && uv run ruff check . && uv run mypy src`  
Expected: all pass.

### Task 2: Define framework-free domain and ports

**Files:**
- Create: `src/pacebase/domain/{__init__.py,entities.py,results.py,errors.py}`
- Create: `src/pacebase/ports/{__init__.py,source.py,repositories.py}`
- Create: `tests/unit/test_domain.py`

- [ ] **Step 1: Write failing domain tests**

```python
def test_activity_identity_is_source_and_external_id() -> None:
    activity = Activity(
        source="intervals",
        external_id="i1",
        activity_type="run",
        start_time=datetime(2026, 8, 11, tzinfo=UTC),
        source_updated_at=None,
    )
    assert activity.identity == ("intervals", "i1")


def test_wellness_preserves_missing_measurements() -> None:
    wellness = DailyWellness(
        date=date(2026, 8, 11), source_updated_at=None, hrv=None, resting_hr=None
    )
    assert wellness.hrv is None
```

- [ ] **Step 2: Run red test**

Run: `uv run pytest tests/unit/test_domain.py -q`  
Expected: FAIL because `Activity` and `DailyWellness` do not exist.

- [ ] **Step 3: Add immutable types and protocols**

Define frozen, keyword-only dataclasses `Activity`, `ActivityStream`, `DailyWellness`, `RawPayload`, `SyncRun`, `SyncCursor`, `SyncItemError`, `Page[T]`, and `RunStreams`. Times are timezone-aware `datetime`; distance is meters; duration is seconds; pace is seconds per kilometre. All optional source metrics use `float | int | None`.

Define protocol methods with async signatures:

```python
class SourceAdapter(Protocol):
    async def activity_pages(self, cursor: str | None) -> AsyncIterator[Page[Mapping[str, Any]]]:
        raise NotImplementedError

    async def wellness_pages(self, cursor: str | None) -> AsyncIterator[Page[Mapping[str, Any]]]:
        raise NotImplementedError

    async def run_streams(self, external_id: str) -> RunStreams | None:
        raise NotImplementedError


class PacebaseRepository(Protocol):
    async def persist_page(
        self,
        *,
        raw_payloads: Sequence[RawPayload],
        activities: Sequence[Activity],
        wellness: Sequence[DailyWellness],
        streams: Mapping[str, RunStreams],
        cursor: SyncCursor | None,
    ) -> None:
        raise NotImplementedError
```

Split query methods into `ActivityReader`, `WellnessReader`, and `SyncStateReader` protocols. Create `tests/factories.py` with `make_activity`, `make_wellness`, `make_raw_payload`, and `make_page` helpers used by every test; `tests/conftest.py` supplies temporary migrated SQLite repositories. Define only domain errors: `ConfigurationError`, `SourceAuthenticationError`, `SourceTransportError`, `SourcePayloadError`, and `NotFoundError`. No domain or port file imports FastMCP, `httpx`, `aiosqlite`, or SQL.

- [ ] **Step 4: Verify imports and tests**

Run: `uv run pytest tests/unit/test_domain.py -q && uv run mypy src/pacebase/domain src/pacebase/ports`  
Expected: all pass; import scan shows no adapter packages in domain/ports.

### Task 3: Implement schema, migrations, and SQLite repositories

**Files:**
- Create: `src/pacebase/adapters/sqlite/{__init__.py,database.py,schema.py,repositories.py}`
- Create: `tests/integration/test_sqlite_repository.py`

- [ ] **Step 1: Write failing persistence tests**

```python
async def test_upsert_updates_projection_but_appends_raw_history(
    repository: SQLiteRepository,
) -> None:
    await repository.persist_page(
        raw_payloads=[raw_v1], activities=[activity_v1], wellness=[], streams={}, cursor=None
    )
    await repository.persist_page(
        raw_payloads=[raw_v2], activities=[activity_v2], wellness=[], streams={}, cursor=None
    )
    assert await repository.activity_count() == 1
    assert await repository.raw_payload_count("activity", "i1") == 2
    assert (await repository.get_activity("i1")).distance_m == activity_v2.distance_m


async def test_transaction_rollback_leaves_cursor_unchanged(repository: SQLiteRepository) -> None:
    await repository.set_cursor("activities", "before")
    with pytest.raises(sqlite3.IntegrityError):
        await repository.persist_page(
            raw_payloads=[invalid_raw], activities=[], wellness=[], streams={}, cursor=next_cursor
        )
    assert (await repository.get_cursor("activities")).last_cursor_value == "before"
```

- [ ] **Step 2: Run red test**

Run: `uv run pytest tests/integration/test_sqlite_repository.py -q`  
Expected: FAIL because SQLite adapter does not exist.

- [ ] **Step 3: Add versioned initial migration and repository**

Use `PRAGMA user_version` with migration version `1`. Create tables `activities`, `activity_streams`, `daily_wellness`, `raw_payloads`, `sync_runs`, and `sync_cursors`; include `source_updated_at` on activity and wellness projections. Add indexes for activity start time/type, stream activity/type, wellness date, and raw entity lookup. Use `UNIQUE(source, external_id)` for activities and `UNIQUE(date)` for wellness.

`raw_payloads` also stores `request_path` and `request_cursor` as retrieval provenance. `SQLiteRepository` exposes `start_sync_run()`, `finish_sync_run(run_id, status, error_summary)`, and `get_cursor(dataset)` alongside the read protocols. `persist_page` begins `BEGIN IMMEDIATE`, inserts every immutable raw record, upserts activity/wellness only if incoming `source_updated_at` is newer or stored value is null, replaces run streams for an updated run, writes cursor only when supplied, then commits. On any exception, rollback and re-raise. Use parameter placeholders only; never interpolate values into SQL.

- [ ] **Step 4: Verify repository behavior**

Run: `uv run pytest tests/integration/test_sqlite_repository.py -q`  
Expected: PASS, including no projection duplicate and rollback cursor safety.

### Task 4: Add Intervals HTTP adapter and provider mapping

**Files:**
- Create: `src/pacebase/adapters/intervals/{__init__.py,client.py,mapper.py}`
- Create: `tests/unit/test_intervals_mapper.py`, `tests/unit/test_intervals_client.py`
- Create: `tests/fixtures/intervals/{activities.json,wellness.json,run_streams.json}`

- [ ] **Step 1: Write failing mapper and retry tests**

```python
def test_map_activity_converts_intervals_run_and_preserves_optional_fields() -> None:
    activity = map_activity(activity_payload, source="intervals")
    assert activity.activity_type == "run"
    assert activity.average_hr is None


async def test_client_retries_429_then_returns_payload(respx_mock: MockRouter) -> None:
    respx_mock.get("https://intervals.icu/api/v1/athlete/0/activities").mock(
        side_effect=[Response(429), Response(200, json=[])]
    )
    assert await client.get_json("/athlete/0/activities") == []


async def test_client_does_not_retry_401_and_error_hides_api_key(respx_mock: MockRouter) -> None:
    route = respx_mock.get("https://intervals.icu/api/v1/athlete/0/activities").respond(401)
    with pytest.raises(SourceAuthenticationError) as caught:
        await client.get_json("/athlete/0/activities")
    assert route.call_count == 1 and "test-secret" not in str(caught.value)
```

- [ ] **Step 2: Run red tests**

Run: `uv run pytest tests/unit/test_intervals_mapper.py tests/unit/test_intervals_client.py -q`  
Expected: FAIL because adapter and fixture mappings do not exist.

- [ ] **Step 3: Implement client and mappings**

Implement `IntervalsClient` over `httpx.AsyncClient`. It owns base URL, personal-key authentication, 30-second timeout, and bounded attempts `3` with exponential delay `1, 2, 4` seconds. Retry only `httpx.TransportError`, HTTP 429, and 500/502/503/504. Respect `Retry-After` when present. Turn 401/403 into `SourceAuthenticationError`; all other response errors into safe source errors. Exception messages contain HTTP method/path/status only, never headers or credentials.

Implement `IntervalsAdapter` around official activity-list, activity-detail/stream, and wellness-list endpoints. It must request a bounded overlap from stored cursor to safely receive revisions. Keep provider JSON untouched in `Page.items`; mapper functions parse it into domain records. Map only fields required by MVP and place absent fields at `None`. Map HR and pace stream samples only for runs; reject malformed timestamps or numeric samples as `SourcePayloadError` tied to external ID.

- [ ] **Step 4: Verify offline adapter tests**

Run: `uv run pytest tests/unit/test_intervals_mapper.py tests/unit/test_intervals_client.py -q`  
Expected: PASS without network access.

### Task 5: Implement sync orchestration and CLI result semantics

**Files:**
- Create: `src/pacebase/application/{__init__.py,sync_service.py}`
- Create: `tests/integration/test_sync_service.py`

- [ ] **Step 1: Write failing sync tests with fake source**

```python
async def test_successful_page_persists_raw_projection_streams_and_cursor(
    service: SyncService,
) -> None:
    outcome = await service.sync()
    assert (
        outcome.exit_code == 0 and outcome.activities_written == 1 and outcome.streams_written == 2
    )


async def test_provider_failure_never_advances_prior_cursor(service: SyncService) -> None:
    outcome = await service.sync()
    assert (
        outcome.exit_code == 1 and await service.repository.cursor_value("activities") == "before"
    )


async def test_bad_item_is_retained_raw_then_run_is_partial_failure(service: SyncService) -> None:
    outcome = await service.sync()
    assert (
        outcome.exit_code == 2
        and outcome.item_error_count == 1
        and outcome.raw_payloads_written == 1
    )
```

- [ ] **Step 2: Run red test**

Run: `uv run pytest tests/integration/test_sync_service.py -q`  
Expected: FAIL because `SyncService` does not exist.

- [ ] **Step 3: Add SyncService**

Implement:

```python
class SyncService:
    async def sync(self) -> SyncOutcome:
        raise NotImplementedError

    async def _sync_dataset(
        self, dataset: Literal["activities", "wellness"], cursor: SyncCursor | None
    ) -> DatasetOutcome:
        raise NotImplementedError
```

Create `SyncRun(started)` first. For each source page, create raw records first, normalize each item independently, fetch streams only for normalized runs, and call one transactional repository method. Advance cursor only from a successfully persisted page. Collect item-specific payload errors; after processing all pages set run `partial-failure` and return outcome exit code `2`. Provider/auth/config/database failures set `failed`, return exit code `1`, and preserve last safe cursor. Clean run sets `succeeded`, exit code `0`. Return counts for raw payloads, inserted/updated activities, wellness records, streams, item errors, and cursor state.

- [ ] **Step 4: Verify idempotency and cursor safety**

Run: `uv run pytest tests/integration/test_sync_service.py -q`  
Expected: PASS for bootstrap, revision, rerun, partial failure, and provider failure.

### Task 6: Add deterministic analytics

**Files:**
- Create: `src/pacebase/analytics/{__init__.py,volume.py,recovery.py,efficiency.py}`
- Create: `tests/unit/test_volume.py`, `tests/unit/test_recovery.py`, `tests/unit/test_efficiency.py`

- [ ] **Step 1: Write failing calculation tests**

```python
def test_volume_reports_7_and_28_day_count_distance_duration() -> None:
    result = calculate_volume(activities, end_day=date(2026, 8, 11))
    assert (result.days_7.count, result.days_28.distance_m, result.days_28.duration_s) == (
        2,
        42_000,
        12_600,
    )


def test_recovery_requires_minimum_14_non_null_samples_for_28_day_baseline() -> None:
    assert recovery.insufficient_data is True
    assert recovery.sample_count == 13


def test_efficiency_uses_only_runs_with_positive_pace_and_hr() -> None:
    result = calculate_efficiency(activities)
    assert result.qualifying_runs == 3 and result.slope is not None
```

- [ ] **Step 2: Run red tests**

Run: `uv run pytest tests/unit/test_volume.py tests/unit/test_recovery.py tests/unit/test_efficiency.py -q`  
Expected: FAIL because calculation modules do not exist.

- [ ] **Step 3: Implement pure calculations**

`volume.py` sums count, distance, and duration in exact athlete-local 7 and 28 day windows. `recovery.py` uses only non-null wellness values in the preceding 28 calendar days and reports baseline mean, latest value, `latest - mean` deviation, sample count, `minimum_sample_count=14`, method string `mean_non_null_28d`, and insufficient data. `efficiency.py` filters to runs with positive average pace and HR, returns qualifying count and least-squares pace-vs-HR slope; with fewer than three qualifying runs it returns no slope and explicit insufficient data. No module imports repository, SQLite, MCP, or wall clock.

- [ ] **Step 4: Verify calculations**

Run: `uv run pytest tests/unit/test_volume.py tests/unit/test_recovery.py tests/unit/test_efficiency.py -q`  
Expected: PASS.

### Task 7: Implement MCP-independent query service

**Files:**
- Create: `src/pacebase/application/query_service.py`
- Create: `tests/integration/test_query_service.py`

- [ ] **Step 1: Write failing query tests**

```python
async def test_get_activity_includes_streams_only_when_requested(service: QueryService) -> None:
    assert (await service.activity(1, include_streams=False)).streams == []
    assert len((await service.activity(1, include_streams=True)).streams) == 2


async def test_recovery_response_exposes_measurements_and_missingness_not_advice(
    service: QueryService,
) -> None:
    result = await service.recovery_status(date(2026, 8, 11))
    assert (
        result.schema_version == "1.0"
        and not hasattr(result, "recommendation")
        and result.method == "mean_non_null_28d"
    )
```

- [ ] **Step 2: Run red test**

Run: `uv run pytest tests/integration/test_query_service.py -q`  
Expected: FAIL because `QueryService` does not exist.

- [ ] **Step 3: Add five application read use cases**

Implement `recent_activities(days: int, sport: str | None)`, `activity(activity_id: int, include_streams: bool)`, `daily_wellness(start: date, end: date)`, `training_summary(start: date, end: date)`, and `recovery_status(day: date | None)`. Validate `days` in `1..3650`, reject inverted ranges, and use configured timezone to create date bounds. Raise `NotFoundError` only for unknown activity IDs. Return domain response dataclasses with `schema_version="1.0"`, requested period, source timestamps, nullable metrics, methods, and insufficient-data fields. The service may coordinate readers and pure analytics only; it must not import FastMCP.

- [ ] **Step 4: Verify application behavior**

Run: `uv run pytest tests/integration/test_query_service.py -q`  
Expected: PASS.

### Task 8: Register stable FastMCP stdio tools

**Files:**
- Create: `src/pacebase/adapters/mcp/{__init__.py,server.py}`
- Create: `tests/integration/test_mcp_contract.py`

- [ ] **Step 1: Write failing contract tests**

```python
async def test_server_registers_exactly_five_mvp_tools(server: FastMCP) -> None:
    assert {tool.name for tool in await server.list_tools()} == EXPECTED_TOOL_NAMES


async def test_recovery_tool_returns_structured_schema_versioned_data(server: FastMCP) -> None:
    result = await invoke_tool(server, "get_recovery_status", {"date": "2026-08-11"})
    assert result.structured_content["schema_version"] == "1.0"
```

- [ ] **Step 2: Run red test**

Run: `uv run pytest tests/integration/test_mcp_contract.py -q`  
Expected: FAIL because MCP server factory does not exist.

- [ ] **Step 3: Implement MCP adapter**

Expose `create_server(query_service: QueryService) -> FastMCP`. Register exactly: `get_recent_activities`, `get_activity`, `get_daily_wellness`, `get_training_summary`, and `get_recovery_status`. Use typed Python inputs and response dataclasses so FastMCP generates JSON schemas and structured content. Each tool delegates once to the matching QueryService method. Translate validation and not-found domain errors into clear tool errors without database or traceback details. Do not add write tools, generic table reads, raw SQL, HTTP transport, advice, or agent-named tools. `mcp.run()` uses FastMCP's default stdio transport.

- [ ] **Step 4: Verify tool contract**

Run: `uv run pytest tests/integration/test_mcp_contract.py -q`  
Expected: PASS; tool list is exactly five.

### Task 9: Add executable CLI composition root

**Files:**
- Create: `src/pacebase/cli.py`
- Create: `tests/integration/test_cli.py`

- [ ] **Step 1: Write failing CLI tests**

```python
def test_sync_returns_zero_for_clean_outcome(fake_runtime: RuntimeFactory) -> None:
    assert main(["sync"], runtime_factory=fake_runtime) == 0


def test_sync_returns_two_for_partial_failure_and_redacts_secret(
    fake_runtime: RuntimeFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["sync"], runtime_factory=fake_runtime) == 2
    assert "test-secret" not in capsys.readouterr().err


def test_serve_starts_mcp_stdio_server_with_no_http_option(fake_runtime: RuntimeFactory) -> None:
    assert main(["serve"], runtime_factory=fake_runtime) == 0
    assert fake_runtime.server.run_kwargs == {}
```

- [ ] **Step 2: Run red test**

Run: `uv run pytest tests/integration/test_cli.py -q`  
Expected: FAIL because CLI entry point does not exist.

- [ ] **Step 3: Implement argparse entry point**

Use standard-library `argparse`, with exactly `sync` and `serve` subcommands. Implement `main(argv: Sequence[str] | None = None, runtime_factory: RuntimeFactory = build_runtime) -> int` so tests inject fakes. Composition root loads settings, opens SQLite repository, applies migrations, creates Intervals adapter and application services. `sync` serializes safe `SyncOutcome` JSON to stdout and returns its specified exit code. `serve` creates QueryService and calls FastMCP `run()` without HTTP configuration. Send operational logs only to stderr, keep stdout clean for MCP, and redact secret values from all exceptions.

- [ ] **Step 4: Verify command behavior**

Run: `uv run pytest tests/integration/test_cli.py -q`  
Expected: PASS.

### Task 10: Add end-to-end fixture and performance proof

**Files:**
- Create: `tests/fixtures/intervals/{revised_activity.json,missing_wellness.json,timezone_boundary.json}`
- Create: `tests/integration/test_full_sync_fixture.py`, `tests/performance/test_read_queries.py`
- Modify: `README.md`

- [ ] **Step 1: Write failing end-to-end and performance tests**

```python
async def test_fixture_bootstrap_revision_rerun_and_failed_cursor_safety(tmp_path: Path) -> None:
    outcome = await sync_fixture_scenarios(tmp_path)
    assert (
        outcome.revision_has_no_duplicate
        and outcome.rerun_is_idempotent
        and outcome.failed_cursor_is_unchanged
    )


async def test_standard_reads_finish_under_one_second_for_10k_activities(
    service: QueryService,
) -> None:
    started = perf_counter()
    await service.training_summary(date(2026, 7, 15), date(2026, 8, 11))
    assert perf_counter() - started < 1.0
```

- [ ] **Step 2: Run red tests**

Run: `uv run pytest tests/integration/test_full_sync_fixture.py tests/performance/test_read_queries.py -q`  
Expected: FAIL until all components are connected and indexed.

- [ ] **Step 3: Complete fixtures, indexes, and operator documentation**

Fixtures contain no real credentials or personal data. Seed 10,000 deterministic activities using a direct repository helper, not HTTP. Add any missing query index proven necessary while retaining only approved schema indexes. Document installation (`uv sync`), required environment variables, `.env` safety, migration behavior, first bootstrap, external cron/systemd invocation example, MCP stdio command, five tool names, data safety boundary, and verification commands. README must not name any particular agent.

- [ ] **Step 4: Run full verification**

Run: `uv run pytest -q && uv run ruff format --check . && uv run ruff check . && uv run mypy src`  
Expected: all pass; performance test meets `< 1.0s` target.

## 6. Documentation scope

- Keep `AGENTS.md` unchanged unless implementation reveals a direct contradiction with approved MVP scope.
- Update `README.md` only with install, configuration, sync, stdio serving, external scheduling, safety boundary, and verification instructions from Task 10.
- Do not create API docs for HTTP, provider extension guides, agent integration docs, or coaching documentation; they are out of scope.

## 7. Plan self-review

### Spec coverage

- Ingestion, raw immutable history, projection revisions, cursor safety: Tasks 3–5.
- Run-only HR/pace streams: Tasks 3–5.
- SQLite and 10k/read target: Tasks 3 and 10.
- Deterministic analytics and explicit missingness: Tasks 6–7.
- Five local stdio MCP reads with stable schemas: Tasks 7–9.
- Secrets, errors, external scheduler, safety boundary: Tasks 1, 4, 5, 9, and 10.
- Offline deterministic testing: every task; full proof in Task 10.

### Consistency checks

- All adapters and repositories are async, matching FastMCP async tool support and `aiosqlite`.
- Domain/protocol dependency rule is maintained in every task.
- Source cursor, source update time, raw retention, and idempotent identity use identical names throughout.
- No task introduces unapproved provider, write capability, network transport, UI, agent behavior, or medical output.
