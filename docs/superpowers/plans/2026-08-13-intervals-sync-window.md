# Intervals Sync Date Window Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Supply valid athlete-local `oldest` and `newest` dates to Intervals activities and wellness endpoints, fixing live-sync HTTP 422 responses while preserving idempotent revision overlap.

**Architecture:** Add pure application-level `DateWindowPlanner`. SyncService obtains most recent terminal completion from repository, asks planner for one shared local-date window, then passes it to both SourceAdapter paginators. Intervals adapter is only responsible for URL serialization. `sync_cursor` remains an atomic page-persistence checkpoint and cannot determine date bounds.

**Tech Stack:** Python 3.14+, standard library `datetime`, `zoneinfo`, `urllib.parse`; pytest, ruff, mypy.

---

## File map

| File | Change |
|---|---|
| `src/pacebase/config.py` | Parse optional `PACEBASE_BOOTSTRAP_OLDEST` safely. |
| `src/pacebase/application/sync_window.py` | Pure window dataclass/planner and pre-HTTP config validation. |
| `src/pacebase/ports/source.py` | Require date window in activity and wellness paginator contracts. |
| `src/pacebase/ports/repositories.py` | Add read protocol for latest terminal completion. |
| `src/pacebase/adapters/sqlite/repositories.py` | Query latest `succeeded`/`partial-failure` completed sync run. |
| `src/pacebase/adapters/intervals/source.py` | Serialize local dates to `oldest`/`newest` query parameters for both endpoints. |
| `src/pacebase/application/sync_service.py` | Plan shared window; remove fake cursor advancement value. |
| `src/pacebase/cli.py` | Pass Settings timezone/bootstrap setting into SyncService wiring. |
| `tests/unit/test_config.py` | Bootstrap-date config cases. |
| `tests/unit/test_sync_window.py` | Pure planner cases. |
| `tests/unit/test_intervals_source.py` | Endpoint query-string contract. |
| `tests/integration/test_sync_service.py` | Shared window propagation and terminal-run behavior. |
| `README.md`, `.env.example` | Document optional bootstrap setting. |

## Acceptance criteria

1. Requests to both list endpoints include `oldest=YYYY-MM-DD` and `newest=YYYY-MM-DD` using athlete timezone dates.
2. First sync uses configured `PACEBASE_BOOTSTRAP_OLDEST` or athlete-local today minus 10 calendar years; newest is local today.
3. Later sync starts at latest terminal run completion converted to athlete local date minus 7 days; newest local today.
4. Invalid/future bootstrap date raises `ConfigurationError` before source HTTP call.
5. Partial-success completion is eligible for incremental window; failed run is not.
6. Sync cursor no longer stores literal `page-complete`; it advances only provider value when present.
7. Tests are offline; no actual Intervals request occurs.

## Tasks

### Task 1: Lock config and planner behavior with red tests

**Files:**
- Modify: `tests/unit/test_config.py`
- Create: `tests/unit/test_sync_window.py`

- [ ] **Step 1: Write failing config tests**

```python
def test_settings_parses_bootstrap_oldest() -> None:
    settings = load_settings(
        env={"INTERVALS_API_KEY": "x", "PACEBASE_BOOTSTRAP_OLDEST": "2018-01-15"}
    )
    assert settings.bootstrap_oldest == date(2018, 1, 15)


@pytest.mark.parametrize("value", ["15-01-2018", "2018-02-30"])
def test_settings_rejects_invalid_bootstrap_oldest(value: str) -> None:
    with pytest.raises(ConfigurationError, match="PACEBASE_BOOTSTRAP_OLDEST"):
        load_settings(env={"INTERVALS_API_KEY": "x", "PACEBASE_BOOTSTRAP_OLDEST": value})
```

- [ ] **Step 2: Write pure planner tests**

```python
def test_planner_bootstraps_from_configured_date() -> None:
    window = DateWindowPlanner(today=date(2026, 8, 13), bootstrap_oldest=date(2018, 1, 15)).plan(
        None
    )
    assert window == SyncDateWindow(oldest=date(2018, 1, 15), newest=date(2026, 8, 13))


def test_planner_uses_seven_day_overlap_after_terminal_completion() -> None:
    completed = datetime(2026, 8, 10, 22, 30, tzinfo=UTC)  # Aug 11 in Europe/Riga
    window = DateWindowPlanner(today=date(2026, 8, 13), timezone=ZoneInfo("Europe/Riga")).plan(
        completed
    )
    assert window.oldest == date(2026, 8, 4)
    assert window.newest == date(2026, 8, 13)
```

Include fallback ten-calendar-year bootstrap, future configured date rejection, date ordering, UTC/Riga boundary conversion, and planner imports limited to stdlib/domain errors.

- [ ] **Step 3: Verify red phase**

Run: `uv run pytest tests/unit/test_config.py tests/unit/test_sync_window.py -q`  
Expected: FAIL because bootstrap setting and planner do not exist.

### Task 2: Implement configuration and pure window planner

**Files:**
- Modify: `src/pacebase/config.py`
- Create: `src/pacebase/application/sync_window.py`

- [ ] **Step 1: Extend Settings safely**

Add `bootstrap_oldest: date | None` to frozen Settings. Parse only strict ISO calendar date through `date.fromisoformat`. Raise `ConfigurationError("PACEBASE_BOOTSTRAP_OLDEST must be YYYY-MM-DD")` on parse error. Do not reject future date until planner receives athlete-local today. `Settings.__repr__` includes date value because it is not secret.

- [ ] **Step 2: Implement exact pure planner**

```python
@dataclass(frozen=True)
class SyncDateWindow:
    oldest: date
    newest: date


class DateWindowPlanner:
    def __init__(
        self, *, today: date, timezone: ZoneInfo, bootstrap_oldest: date | None = None
    ) -> None:
        raise NotImplementedError

    def plan(self, last_terminal_completed_at: datetime | None) -> SyncDateWindow:
        raise NotImplementedError
```

When no completion exists, reject bootstrap date after `today`; otherwise use it. Fallback bootstrap uses `today.replace(year=today.year - 10)`, with Feb 29 converted to Feb 28 if replacement raises `ValueError`. When completion exists, require timezone-aware datetime, convert to configured timezone, take local date then subtract `timedelta(days=7)`. Always return newest as supplied `today`. No HTTP, SQL, adapter, or current-clock imports.

- [ ] **Step 3: Verify green**

Run: `uv run pytest tests/unit/test_config.py tests/unit/test_sync_window.py -q`  
Expected: PASS.

### Task 3: Pass required query dates through source port and adapter

**Files:**
- Modify: `src/pacebase/ports/source.py`
- Modify: `src/pacebase/adapters/intervals/source.py`
- Create: `tests/unit/test_intervals_source.py`

- [ ] **Step 1: Write failing URL contract tests**

```python
@pytest.mark.asyncio
async def test_activity_page_request_uses_local_oldest_and_newest(fake_client: FakeClient) -> None:
    adapter = IntervalsAdapter(client=fake_client)
    await anext(adapter.activity_pages(window=SyncDateWindow(date(2016, 8, 13), date(2026, 8, 13))))
    assert fake_client.paths == ["/athlete/0/activities?oldest=2016-08-13&newest=2026-08-13"]


@pytest.mark.asyncio
async def test_wellness_page_request_uses_same_window(fake_client: FakeClient) -> None:
    adapter = IntervalsAdapter(client=fake_client)
    await anext(adapter.wellness_pages(window=SyncDateWindow(date(2016, 8, 13), date(2026, 8, 13))))
    assert fake_client.paths == ["/athlete/0/wellness?oldest=2016-08-13&newest=2026-08-13"]
```

- [ ] **Step 2: Verify red phase**

Run: `uv run pytest tests/unit/test_intervals_source.py -q`  
Expected: FAIL because paginator does not accept window and URLs omit parameters.

- [ ] **Step 3: Update adapter contract and serialization**

Change SourceAdapter `activity_pages` and `wellness_pages` to receive `window: SyncDateWindow`; remove cursor argument. Build query strings with `urllib.parse.urlencode` in fixed order `oldest`, `newest`; values use `date.isoformat()`. Keep raw endpoint path/provenance intact; never log request URLs in CLI output. Source adapters do not compute dates.

- [ ] **Step 4: Verify green**

Run: `uv run pytest tests/unit/test_intervals_source.py tests/unit/test_intervals_client.py -q`  
Expected: PASS.

### Task 4: Plan per-sync window from terminal lifecycle state

**Files:**
- Modify: `src/pacebase/ports/repositories.py`
- Modify: `src/pacebase/adapters/sqlite/repositories.py`
- Modify: `src/pacebase/application/sync_service.py`
- Modify: `src/pacebase/cli.py`
- Modify: `tests/integration/test_sync_service.py`

- [ ] **Step 1: Write failing service integration tests**

```python
@pytest.mark.asyncio
async def test_sync_passes_same_bootstrap_window_to_activity_and_wellness(
    fake_source: FakeSourceAdapter,
) -> None:
    outcome = await SyncService(source=fake_source, repository=repo, window_planner=planner).sync()
    assert outcome.exit_code == 0
    assert fake_source.activity_windows == [SyncDateWindow(date(2016, 8, 13), date(2026, 8, 13))]
    assert fake_source.wellness_windows == fake_source.activity_windows


@pytest.mark.asyncio
async def test_failed_run_does_not_replace_latest_terminal_completion() -> None:
    assert await repository.latest_terminal_completed_at() == completed_at_before_failed_run
```

Assert partial-failure completes terminal lifecycle and becomes next eligible overlap baseline; assert source adapters never receive cursor values. Assert database cursor only updates from `page.next_cursor` when non-null — no literal `page-complete` is stored.

- [ ] **Step 2: Verify red phase**

Run: `uv run pytest tests/integration/test_sync_service.py -q`  
Expected: FAIL because service still derives/forwards cursor and no terminal completion query exists.

- [ ] **Step 3: Implement repository/service wiring**

Add `latest_terminal_completed_at() -> datetime | None` to SyncStateReader and SQLite repository. Query `sync_runs` where status is `succeeded` or `partial-failure`, `completed_at IS NOT NULL`, ordered by completion descending, limit one. SyncService receives configured `DateWindowPlanner`; at start reads this timestamp, plans one `SyncDateWindow`, and passes it to both datasets.

Update CLI `build_runtime` to construct planner with `today=datetime.now(tz=settings.timezone).date()`, `settings.timezone`, and `settings.bootstrap_oldest` and pass it to SyncService. In `_sync_dataset`, persist `cursor=None` when `page.next_cursor is None`; otherwise persist the actual provider token. Existing failure path must not finish a failed run as terminal success.

- [ ] **Step 4: Verify service integration**

Run: `uv run pytest tests/integration/test_sync_service.py tests/integration/test_full_sync_fixture.py -q`  
Expected: PASS.

### Task 5: Document configuration and run full verification

**Files:**
- Modify: `.env.example`
- Modify: `README.md`

- [ ] **Step 1: Document date-window settings**

Add commented `.env.example` entry:

```dotenv
# Optional first-sync earliest date; YYYY-MM-DD. Defaults to athlete-local today minus 10 years.
PACEBASE_BOOTSTRAP_OLDEST=
```

README configuration table explains optional setting. Sync section documents first-sync 10-year default, configured override, seven-day incremental overlap, athlete-local request dates, and invalid/future date fails before HTTP. Do not reveal date ranges in normal CLI logs.

- [ ] **Step 2: Run complete verification**

Run: `uv run pytest -q -W error && uv run ruff format --check . && uv run ruff check . && uv run mypy src && git diff --check`  
Expected: all pass with no live HTTP.

## Plan self-review

- 422 root cause and both required endpoint parameters: Task 3.
- Bootstrap config/fallback/invalid/future rules: Tasks 1–2.
- Athlete timezone, seven-day overlap, terminal run state, cursor correction: Task 4.
- Offline tests and docs: Tasks 1–5.
- No provider pagination, schema migration, scheduler, UI, or new provider scope added.
