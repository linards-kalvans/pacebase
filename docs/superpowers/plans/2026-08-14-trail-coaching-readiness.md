# Trail Coaching Readiness Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add deterministic, generic MCP read tools that expose trail-race evidence, daily training readiness, and proposed-session load context from locally stored fitness data.

**Architecture:** New pure analytics calculate run load, trail specificity, evidence coverage, suitability, heuristic probability ranges, and session context from supplied activity/wellness records. `QueryService` selects athlete-local repository windows and composes these analytics; FastMCP only validates ISO dates/numeric bounds and serializes returned dataclasses. Hermes remains responsible for GPX and weather acquisition, plans, check-ins, recommendations, and approval flow.

**Tech Stack:** Python 3.14, frozen dataclasses, `aiosqlite`, FastMCP stdio, pytest/pytest-asyncio, ruff, mypy.

---

## Locked contract decisions

No schema migration, source adapter, or raw-payload change is needed. Existing `activities` columns already contain `type`, `start_time`, `duration`, `distance`, `elevation_gain`, and nullable `training_load`; `daily_wellness` already supports recovery context.

Add three MCP read tools. Leave every existing tool and response unchanged.

| Tool | Inputs | Required output intent |
|---|---|---|
| `get_trail_race_readiness` | `race_date: YYYY-MM-DD`, `distance_m: float`, `elevation_gain_m: float` | Race-horizon validation, evidence ratios, suitability, non-calibrated heuristic probability range, confidence, limiter, missingness, method. |
| `get_training_readiness` | `target_date: YYYY-MM-DD | null` | Existing recovery measurements plus 7/28-day run totals, 28-day non-run provider load when available, latest activity metadata, and missingness. |
| `assess_session_load` | `activity_type: str`, `distance_m: float | null`, `duration_s: int | null`, `elevation_gain_m: float | null`, `planned_week_run_distance_m: float | null` | Existing readiness context, proposed values, projected weekly running distance where computable, comparable completed activities, and missingness. |

All new response dataclasses set `schema_version="1.1"`. `method` identifies every calculation. They contain no `recommendation`, `advice`, `diagnosis`, `risk_score`, `prescription`, `plan`, or agent-specific field.

### Deterministic v1 policy

- Assess race readiness from the latest 90 athlete-local calendar days ending at assessment day. Race date is validated as 1–62 days after assessment day; it is not used as a future data-query bound.
- A qualifying run has a timezone-aware `start_time`, positive numeric `distance`, and occurs inside the 90-day window. Elevation is independently nullable; never interpret missing elevation as `0`.
- Compute `max_single_run_distance_m`, `max_single_run_elevation_gain_m`, 28-day run distance/climb/time/count, 7-day run distance/climb/time/count, and 28-day non-run `training_load` sum only when at least one non-null provider value exists. Return `null` for absent provider load and report its sample count.
- If fewer than three qualifying 90-day runs exist, race output is `insufficient_evidence`, `confidence="low"`, and leaves suitability score/probability bounds `null`.
- If race elevation is positive but fewer than three qualifying runs report elevation, output is also `insufficient_evidence`; report `missing_run_elevation`.
- Otherwise score evidence on a 0–100 scale: `45 * min(max_distance / race_distance, 1) + 35 * min(max_elevation / race_elevation, 1) + 20 * min(run_distance_28d / race_distance, 1)`. For a zero-elevation route, grant the 35 elevation points and omit elevation as a missing requirement. Round score to one decimal place.
- `suitable` means score >= 75. `stretch` means score < 75 with sufficient evidence. This is an evidence label, not a training prescription or finish guarantee.
- Confidence is `high` for at least 12 qualifying runs with required elevation coverage, `medium` for 6–11, and `low` for 3–5. Probability range is score plus/minus 10, 20, or 30 points respectively, clipped to 0–100 and rounded to whole percentages. It is `null` for insufficient evidence and labeled by method as a non-calibrated heuristic.
- Limiter is `distance_endurance`, `vertical_specificity`, or `recent_training_exposure` for the smallest of the three evidence components. Insufficient evidence uses `data_gap`.
- Session assessment must not infer load where values are absent. For a proposed run with `distance_m`, compute projected weekly distance only when caller supplied `planned_week_run_distance_m`; otherwise return `null`. Include the three most recent same-type completed activities (date, distance, duration, elevation) only when present.

## File map

| File | Change | Responsibility |
|---|---|---|
| `src/pacebase/analytics/trail_readiness.py` | Create | Pure dataclasses and calculations for run/non-run windows, race readiness, and session load context. |
| `src/pacebase/analytics/__init__.py` | Modify | Re-export public analytics result types/functions. |
| `src/pacebase/application/query_service.py` | Modify | Query 90-day activity and 28-day wellness windows with athlete-local boundaries; return new application results. |
| `src/pacebase/adapters/mcp/server.py` | Modify | Register/validate/serialize three generic MCP tools. |
| `tests/unit/test_trail_readiness.py` | Create | Deterministic pure-analytics TDD coverage. |
| `tests/integration/test_query_service.py` | Modify | SQLite-backed use-case, date-window, nullable-data tests. |
| `tests/integration/test_mcp_contract.py` | Modify | Exact eight-tool contract, schemas, validation, generic/no-advice surface checks. |
| `tests/performance/test_read_queries.py` | Modify | 10,000-activity timing for three new read use cases. |
| `README.md` | Modify | Document tool names, inputs, ownership boundary, and heuristic caveat. |
| `docs/superpowers/specs/2026-08-14-trail-coaching-readiness-design.md` | Modify | Replace conceptual `assess_planned_session` name with approved generic `assess_session_load`; record locked contract. |

### Task 1: Write pure trail-readiness analytics tests

**Files:**
- Create: `tests/unit/test_trail_readiness.py`

- [ ] **Step 1: Write failing race-evidence tests**

```python
from datetime import UTC, date, datetime, timedelta

import pytest

from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

TODAY = date(2026, 8, 14)


def run(
    days_ago: int,
    *,
    distance: float | None,
    elevation: float | None,
) -> dict[str, object]:
    return {
        "activity_type": "run",
        "start_time": datetime.combine(TODAY - timedelta(days=days_ago), datetime.min.time(), UTC),
        "distance": distance,
        "duration": 3600,
        "elevation_gain": elevation,
        "training_load": None,
    }


def test_race_readiness_reports_ratios_score_limiter_and_low_confidence_range() -> None:
    result = calculate_trail_race_readiness(
        [
            run(2, distance=20_000, elevation=1_000),
            run(9, distance=15_000, elevation=700),
            run(20, distance=10_000, elevation=500),
        ],
        race_distance_m=35_000,
        race_elevation_gain_m=1_600,
        assessment_day=TODAY,
        tz=UTC,
    )
    assert result.suitability == "stretch"
    assert result.confidence == "low"
    assert result.max_single_run_distance_m == 20_000
    assert result.max_single_run_elevation_gain_m == 1_000
    assert result.distance_ratio == pytest.approx(20_000 / 35_000)
    assert result.elevation_ratio == pytest.approx(1_000 / 1_600)
    assert result.probability_lower_percent is not None
    assert result.probability_upper_percent is not None
    assert result.limiter == "vertical_specificity"
    assert result.method == "trail_readiness_v1_90d_non_calibrated"


def test_race_readiness_returns_insufficient_evidence_without_three_runs() -> None:
    result = calculate_trail_race_readiness(
        [run(2, distance=20_000, elevation=1_000)],
        race_distance_m=35_000,
        race_elevation_gain_m=1_600,
        assessment_day=TODAY,
        tz=UTC,
    )
    assert result.suitability == "insufficient_evidence"
    assert result.confidence == "low"
    assert result.evidence_score is None
    assert result.probability_lower_percent is None
    assert "insufficient_qualifying_runs" in result.missing_data


def test_race_readiness_never_converts_missing_elevation_to_zero() -> None:
    result = calculate_trail_race_readiness(
        [
            run(2, distance=20_000, elevation=None),
            run(9, distance=15_000, elevation=None),
            run(20, distance=10_000, elevation=None),
        ],
        race_distance_m=35_000,
        race_elevation_gain_m=1_600,
        assessment_day=TODAY,
        tz=UTC,
    )
    assert result.suitability == "insufficient_evidence"
    assert result.max_single_run_elevation_gain_m is None
    assert "missing_run_elevation" in result.missing_data
```

Add tests for 90-day athlete-local exclusion, 7/28-day boundaries, zero-elevation routes, all confidence thresholds, and exact lower/upper clipping at `0` and `100`.

- [ ] **Step 2: Run analytics tests and verify red phase**

Run: `uv run pytest tests/unit/test_trail_readiness.py -q`

Expected: collection fails because `pacebase.analytics.trail_readiness` does not exist.

- [ ] **Step 3: Write failing training-readiness and session-context tests**

Add tests that assert:

```python
def test_training_context_reports_non_run_load_only_when_provider_values_exist() -> None:
    context = calculate_training_context(
        [
            run(1, distance=10_000, elevation=300),
            {**run(2, distance=0, elevation=None), "activity_type": "ride", "training_load": 48.0},
            {
                **run(3, distance=0, elevation=None),
                "activity_type": "strength",
                "training_load": None,
            },
        ],
        assessment_day=TODAY,
        tz=UTC,
    )
    assert context.non_run_training_load_28d == 48.0
    assert context.non_run_training_load_sample_count == 1


def test_session_context_returns_null_projected_week_without_caller_week_plan() -> None:
    result = calculate_session_load_context(
        [run(1, distance=10_000, elevation=300)],
        activity_type="run",
        distance_m=15_000,
        duration_s=None,
        elevation_gain_m=500,
        planned_week_run_distance_m=None,
        assessment_day=TODAY,
        tz=UTC,
    )
    assert result.projected_week_run_distance_m is None
    assert set(result.__dataclass_fields__).isdisjoint(
        {"recommendation", "advice", "diagnosis", "risk_score", "prescription", "plan"}
    )
```

Add a second case with `planned_week_run_distance_m=42_000` expecting `57_000` projected meters and three most-recent same-type records at most.

- [ ] **Step 4: Run tests and verify red phase**

Run: `uv run pytest tests/unit/test_trail_readiness.py -q`

Expected: failures identify missing calculation functions and result dataclasses.

### Task 2: Implement pure analytics

**Files:**
- Create: `src/pacebase/analytics/trail_readiness.py`
- Modify: `src/pacebase/analytics/__init__.py`
- Test: `tests/unit/test_trail_readiness.py`

- [ ] **Step 1: Define frozen public result types and method constants**

Create `trail_readiness.py` with these public signatures:

```python
RACE_METHOD = "trail_readiness_v1_90d_non_calibrated"
TRAINING_CONTEXT_METHOD = "training_readiness_v1_7d_28d_athlete_local"
SESSION_METHOD = "session_load_v1_context_only"


@dataclass(frozen=True, kw_only=True)
class LoadWindow:
    days: int
    run_count: int
    run_distance_m: float | None
    run_duration_s: int | None
    run_elevation_gain_m: float | None


@dataclass(frozen=True, kw_only=True)
class TrainingContext:
    schema_version: str = "1.1"
    method: str = TRAINING_CONTEXT_METHOD
    days_7: LoadWindow
    days_28: LoadWindow
    non_run_training_load_28d: float | None
    non_run_training_load_sample_count: int
    latest_activity_date: date | None
    latest_activity_type: str | None
    missing_data: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class TrailRaceReadinessResult:
    schema_version: str = "1.1"
    method: str = RACE_METHOD
    suitability: str
    confidence: str
    evidence_score: float | None
    probability_lower_percent: int | None
    probability_upper_percent: int | None
    max_single_run_distance_m: float | None
    max_single_run_elevation_gain_m: float | None
    distance_ratio: float | None
    elevation_ratio: float | None
    recent_distance_ratio: float | None
    limiter: str
    qualifying_run_count: int
    elevation_qualified_run_count: int
    training_context: TrainingContext
    missing_data: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class SessionLoadContextResult:
    schema_version: str = "1.1"
    method: str = SESSION_METHOD
    activity_type: str
    proposed_distance_m: float | None
    proposed_duration_s: int | None
    proposed_elevation_gain_m: float | None
    projected_week_run_distance_m: float | None
    training_context: TrainingContext
    comparable_activities: tuple[ComparableActivity, ...]
    missing_data: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class ComparableActivity:
    date: date
    distance_m: float | None
    duration_s: int | None
    elevation_gain_m: float | None
```

Also define only private helpers for validating aware timestamps, athlete-local dates, and nullable numeric aggregation.

- [ ] **Step 2: Implement windows and missingness without zero filling**

Implement `calculate_training_context(activities, *, assessment_day, tz)`:

- Sort valid timezone-aware activity records newest-first using athlete-local date.
- Create 7- and 28-day `LoadWindow` values for `activity_type == "run"`.
- A window with zero known run distance/duration/elevation returns `None` for that metric rather than `0.0`; a populated aggregate includes only supplied values and places a metric-specific marker in `missing_data` when any in-window run omitted it.
- Sum 28-day non-run `training_load` only across numeric values; return `None` with sample count `0` when no provider value exists.
- Reject a naive run `start_time` with the same `ValueError` behavior as `volume.py`; silently skip records with missing/non-datetime timestamps and add `missing_activity_start_time`.

- [ ] **Step 3: Implement deterministic race and session calculations**

Implement exactly:

```python
def calculate_trail_race_readiness(
    activities: list[dict[str, Any]],
    *,
    race_distance_m: float,
    race_elevation_gain_m: float,
    assessment_day: date,
    tz: tzinfo | None,
) -> TrailRaceReadinessResult: ...


def calculate_session_load_context(
    activities: list[dict[str, Any]],
    *,
    activity_type: str,
    distance_m: float | None,
    duration_s: int | None,
    elevation_gain_m: float | None,
    planned_week_run_distance_m: float | None,
    assessment_day: date,
    tz: tzinfo | None,
) -> SessionLoadContextResult: ...
```

Validate `race_distance_m > 0`, `race_elevation_gain_m >= 0`, supplied proposed distances/elevations `>= 0`, supplied duration `> 0`, and planned weekly run distance `>= 0`. A session must supply at least one of distance, duration, or elevation. These functions raise `ValueError`; MCP translates it.

Use the locked scoring, evidence, confidence, probability, limiter, and nullable-projection policy above. `comparable_activities` is newest-first, max three, same exact `activity_type`, inside 90 days, with no invented metrics.

- [ ] **Step 4: Re-export analytics surface**

Update `analytics/__init__.py` to export only:

```python
from pacebase.analytics.trail_readiness import (
    SessionLoadContextResult,
    TrailRaceReadinessResult,
    TrainingContext,
    calculate_session_load_context,
    calculate_trail_race_readiness,
    calculate_training_context,
)
```

Add these names to `__all__`; retain every existing export.

- [ ] **Step 5: Run unit test, formatter, and static analysis**

Run:

```bash
uv run pytest tests/unit/test_trail_readiness.py -q
uv run ruff format --check src/pacebase/analytics tests/unit/test_trail_readiness.py
uv run ruff check src/pacebase/analytics tests/unit/test_trail_readiness.py
uv run mypy src/pacebase/analytics
```

Expected: all pass.

### Task 3: Add QueryService use cases and integration tests

**Files:**
- Modify: `src/pacebase/application/query_service.py`
- Modify: `tests/integration/test_query_service.py`
- Test: `tests/integration/test_query_service.py`

- [ ] **Step 1: Write failing SQLite-backed use-case tests**

Add seeded activities containing recent runs with elevation, a ride with `training_load`, and 28 wellness days. Test these signatures:

```python
race = await service.trail_race_readiness(
    race_date=date(2026, 9, 23),
    distance_m=35_000,
    elevation_gain_m=1_600,
)
readiness = await service.training_readiness(day=date(2026, 8, 14))
session = await service.assess_session_load(
    activity_type="run",
    distance_m=15_000,
    duration_s=None,
    elevation_gain_m=600,
    planned_week_run_distance_m=42_000,
    day=date(2026, 8, 14),
)
```

Assert `race.schema_version == "1.1"`, `race.method` is the locked method, `readiness.recovery` contains `RecoveryResult`, `readiness.training_context.non_run_training_load_28d` is `48.0`, and `session.projected_week_run_distance_m == 57_000`.

Add validation cases: race date equal to assessment day, 63 days away, invalid distance/elevation, session with no load dimensions, and reversed/invalid values each raise `ValueError` before a repository call. Add a Europe/Riga boundary test proving an activity at local midnight participates in the correct 7/28/90-day windows.

- [ ] **Step 2: Run integration tests and verify red phase**

Run: `uv run pytest tests/integration/test_query_service.py -q`

Expected: failures because the three `QueryService` methods and result dataclasses do not exist.

- [ ] **Step 3: Add application result wrappers and helpers**

In `query_service.py`, add:

```python
RACE_HORIZON_MIN_DAYS = 1
RACE_HORIZON_MAX_DAYS = 62


@dataclass(frozen=True, kw_only=True)
class TrainingReadinessResult:
    schema_version: str = "1.1"
    recovery: RecoveryResult
    training_context: TrainingContext
    insufficient_data: bool


async def trail_race_readiness(
    self, *, race_date: date, distance_m: float, elevation_gain_m: float
) -> TrailRaceReadinessResult: ...


async def training_readiness(self, *, day: date | None = None) -> TrainingReadinessResult: ...


async def assess_session_load(
    self,
    *,
    activity_type: str,
    distance_m: float | None,
    duration_s: int | None,
    elevation_gain_m: float | None,
    planned_week_run_distance_m: float | None,
    day: date | None = None,
) -> SessionLoadContextResult: ...
```

Introduce one private `_activity_range(start_day, end_day)` helper that anchors athlete-local midnight/minute-max to the configured timezone then converts both to UTC, matching existing `training_summary` boundary behavior. It must fetch exactly 90 days for race/session comparability and 28 days for daily readiness. Keep `_activity_to_dict` single-source and extend it to include `elevation_gain` and `training_load`.

Race method gets `assessment_day = self._today()`, validates `1 <= (race_date - assessment_day).days <= 62`, fetches the 90-day history ending assessment day, and delegates once. Training readiness gets 28-day activity and wellness histories, calls existing `calculate_recovery` and new `calculate_training_context`, and sets `insufficient_data` if either reports insufficient/missing required data. Session method uses assessment day default and 90-day history, delegates once.

- [ ] **Step 4: Run targeted integration tests**

Run: `uv run pytest tests/integration/test_query_service.py -q`

Expected: pass, including timezone, nullability, and horizon validation cases.

### Task 4: Expose and test MCP contracts

**Files:**
- Modify: `src/pacebase/adapters/mcp/server.py`
- Modify: `tests/integration/test_mcp_contract.py`
- Test: `tests/integration/test_mcp_contract.py`

- [ ] **Step 1: Write failing MCP contract tests**

Replace five-tool expectation with:

```python
EXPECTED_TOOL_NAMES = {
    "get_recent_activities",
    "get_activity",
    "get_daily_wellness",
    "get_training_summary",
    "get_recovery_status",
    "get_trail_race_readiness",
    "get_training_readiness",
    "assess_session_load",
}
```

Keep prohibited write/raw/HTTP/agent/Hermes/coach/medical terms. Remove only the broad `"plan"` substring because `planned_week_run_distance_m` is an input, not stored plan state; add a test that no output schema/property contains `recommendation`, `advice`, `diagnosis`, `risk_score`, or `prescription`.

Assert new input schemas include exactly expected required inputs:

```python
assert {"race_date", "distance_m", "elevation_gain_m"} <= set(race_tool.inputSchema["properties"])
assert "target_date" in readiness_tool.inputSchema["properties"]
assert {
    "activity_type",
    "distance_m",
    "duration_s",
    "elevation_gain_m",
    "planned_week_run_distance_m",
} <= set(session_tool.inputSchema["properties"])
```

Use a minimal `QueryService` fake or real seeded service to invoke each function-tool; assert date parsing failure becomes an MCP `RuntimeError` message and successful returned dict has `schema_version == "1.1"`, calculation metadata, explicit nulls, and no advice fields.

- [ ] **Step 2: Run MCP tests and verify red phase**

Run: `uv run pytest tests/integration/test_mcp_contract.py -q`

Expected: the tool-name assertion fails because the three registrations do not exist.

- [ ] **Step 3: Register tools with adapters-only validation/serialization**

In `create_server`, add three `@mcp.tool` functions. Reuse `_parse_iso_date_param`; add `_optional_non_negative_float`, `_optional_positive_int`, and `_serialize_training_context` helpers. Helpers may validate/serialize only; they must not calculate readiness or query the database.

Implement call flow exactly:

```python
result = await query_service.trail_race_readiness(
    race_date=_parse_iso_date_param(race_date, "race_date"),
    distance_m=distance_m,
    elevation_gain_m=elevation_gain_m,
)
```

Catch `ValueError` and translate through `_server_error`. Serialize nested recovery/context/ComparableActivity dataclasses to explicit JSON-safe dictionaries. Preserve `None` as JSON `null`. Tool docstrings must say results are deterministic evidence/context, non-calibrated where relevant, and do not provide medical or training prescriptions.

Update `EXPECTED_TOOL_NAMES` in `server.py` to exactly eight names.

- [ ] **Step 4: Run MCP contract tests**

Run: `uv run pytest tests/integration/test_mcp_contract.py -q`

Expected: pass.

### Task 5: Protect read performance

**Files:**
- Modify: `tests/performance/test_read_queries.py`
- Test: `tests/performance/test_read_queries.py`

- [ ] **Step 1: Write failing performance tests for new service reads**

Extend 10,000-row seeds so every run has deterministic `elevation_gain` and every third non-run has numeric `training_load`. Add three `@pytest.mark.slow` tests, each timing one await with `perf_counter()` and asserting `elapsed < 1.0`:

```python
await service.trail_race_readiness(
    race_date=date(2026, 9, 23),
    distance_m=35_000,
    elevation_gain_m=1_600,
)
await service.training_readiness(day=date(2026, 8, 11))
await service.assess_session_load(
    activity_type="run",
    distance_m=15_000,
    duration_s=None,
    elevation_gain_m=600,
    planned_week_run_distance_m=42_000,
    day=date(2026, 8, 11),
)
```

- [ ] **Step 2: Run performance tests**

Run: `uv run pytest tests/performance/test_read_queries.py -q`

Expected: pass after Tasks 2–4. If any test exceeds one second, profile query counts and reduce duplicate repository reads in `QueryService`; do not add cache tables or materialized analytics.

### Task 6: Document consumer contract and locked design

**Files:**
- Modify: `README.md`
- Modify: `docs/superpowers/specs/2026-08-14-trail-coaching-readiness-design.md`

- [ ] **Step 1: Update README MCP table and boundary text**

Add the three tools to the existing table with concise input/return descriptions. Add a `Trail readiness boundary` subsection stating:

- Consumer downloads/parses GPX and fetches weather.
- Pacebase accepts normalized route facts only and stores neither race nor plan state.
- Race suitability and percentage range are deterministic, non-calibrated heuristics with evidence/missingness; not finish guarantees, diagnosis, or prescriptions.
- Consumers own recommendations, plan changes, notifications, and approvals.

- [ ] **Step 2: Align approved design contract name**

Replace `assess_planned_session` with `assess_session_load` in the approved design spec. Record the finalized three input sets and exact generic/no-persistence boundary. Do not expand scope into GPX parsing or weather integration.

### Task 7: Full verification and review handoff

**Files:**
- Verify only all modified/created files from Tasks 1–6.

- [ ] **Step 1: Run targeted suites**

```bash
uv run pytest tests/unit/test_trail_readiness.py -q
uv run pytest tests/integration/test_query_service.py -q
uv run pytest tests/integration/test_mcp_contract.py -q
uv run pytest tests/performance/test_read_queries.py -q
```

Expected: every collected test passes; no test skip is accepted as success.

- [ ] **Step 2: Run repository quality gates**

```bash
uv run pytest -q
uv run ruff format --check .
uv run ruff check .
uv run mypy src
```

Expected: all commands exit `0`.

- [ ] **Step 3: Inspect scope and contract evidence**

Verify no schema migration, SQLite repository change, source adapter change, GPX parser, weather client, plan persistence, write MCP tool, agent-specific name, or medical/advice field appears in the diff. Confirm existing five MCP tool response fields retain their prior schema version and fields.

- [ ] **Step 4: Commit only if explicitly requested by user**

Do not commit as part of this plan unless the user explicitly asks. If asked, inspect `git status`, full diff, and the last ten commits before staging only intended files.

## Acceptance criteria mapping

| Requirement | Plan coverage |
|---|---|
| Trail race 15–50k+ within two months | Tasks 1–4: validated 1–62 day race date, positive route dimensions, generic meters inputs. |
| Current load/trend, endurance, limiter | Tasks 1–3: 7/28 windows, 90-day maxima, ratios, deterministic limiter. |
| Suitability + probability + fair uncertainty | Tasks 1–2: three status values, non-calibrated band, confidence, evidence/missingness, no zero fill. |
| Daily briefing facts | Tasks 2–4: recovery plus training context generic read tool. |
| 10k vs 15–20k trail question | Tasks 2–4: session load context and comparable history; Hermes decides advice. |
| Strength vs stretching context | Tasks 2–4: generic non-run context + recovery; no prescription. |
| Other activities count | Tasks 1–3: nullable 28-day non-run provider training load separate from running totals. |
| Agent-neutral, local, safe | Tasks 4, 6, 7: no GPX/weather/plan state, no advice fields, contract checks. |
| Under-one-second read performance | Task 5 and Task 7. |

## Plan self-review

- **Spec coverage:** All approved outcomes map to a task. GPX/weather/plan state remain intentionally consumer-owned and are documented as non-goals.
- **Placeholders:** None. Dates, bounds, methods, status values, public signatures, validation, formulas, tests, and commands are specified.
- **Type consistency:** `TrailRaceReadinessResult`, `TrainingContext`, and `SessionLoadContextResult` originate in analytics; `QueryService` returns/contains those exact types; MCP serializes them without modifying calculations.
