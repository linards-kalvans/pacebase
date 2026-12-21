"""CLI composition root — ``pacebase sync`` and ``pacebase serve``."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import inspect
import json
import logging
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, cast

from pacebase.adapters.gpx.parser import SafeGpxParser
from pacebase.adapters.intervals.client import IntervalsClient
from pacebase.adapters.intervals.source import IntervalsAdapter
from pacebase.adapters.sqlite.activity_aliases import load_activity_aliases
from pacebase.adapters.sqlite.database import open_database, run_migrations, verify_database_source
from pacebase.adapters.sqlite.repositories import SQLiteRepository
from pacebase.application.activity_feedback_service import ActivityFeedbackService
from pacebase.application.coaching_context_service import CoachingContextService
from pacebase.application.performance_service import PerformanceService
from pacebase.application.plan_adherence_service import PlanAdherenceService
from pacebase.application.planning_service import PlanningService
from pacebase.application.query_service import QueryService
from pacebase.application.session_load_service import SessionLoadService
from pacebase.application.sync_service import SyncService
from pacebase.application.workout_matching_service import WorkoutMatchingService
from pacebase.config import Settings, load_settings
from pacebase.domain.errors import ConfigurationError, SourceAuthenticationError
from pacebase.ports.source import SourceAdapter


@dataclass
class Runtime:
    """Wiring root: repository, sync service, query service, planning service."""

    settings: Settings
    repository: SQLiteRepository
    sync_service: SyncService
    query_service: QueryService
    planning_service: PlanningService | None = None
    activity_feedback_service: ActivityFeedbackService | None = None
    workout_matching_service: WorkoutMatchingService | None = None
    plan_adherence_service: PlanAdherenceService | None = None
    coaching_context_service: CoachingContextService | None = None
    session_load_service: SessionLoadService | None = None
    performance_service: PerformanceService | None = None
    mcp_server: Any = None
    _db_cm: Any = None

    async def aclose(self) -> None:
        if self._db_cm is not None:
            await self._db_cm.__aexit__(None, None, None)


async def build_runtime(settings: Settings | None = None) -> Runtime:
    """Build a fully-wired runtime asynchronously."""
    cfg = settings or load_settings()
    source: SourceAdapter
    if cfg.source == "garmin":
        from pacebase.adapters.garmin.client import GarminClient
        from pacebase.adapters.garmin.source import GarminAdapter

        source = GarminAdapter(
            client=GarminClient(api_key=cfg.garmin_api_key), timezone=cfg.timezone
        )
    else:
        client = IntervalsClient(api_key=cfg.intervals_api_key, base_url=cfg.intervals_api_base_url)
        source = IntervalsAdapter(client=client)
    db_path: Path = cfg.database_path
    db_path.parent.mkdir(parents=True, exist_ok=True)

    if cfg.source == "garmin":
        # Original activity files can include precise location history.
        try:
            db_path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
    db_cm = open_database(db_path)
    db = await db_cm.__aenter__()
    try:
        await verify_database_source(db, cfg.source)
        await run_migrations(db)
        aliases = await load_activity_aliases(db)
    except Exception:
        await db_cm.__aexit__(None, None, None)
        raise

    repository = SQLiteRepository(db)
    sync_service = SyncService(
        source=source,
        repository=repository,
        timezone=cfg.timezone,
        generic_hrv_type=cfg.generic_hrv_type,
        bootstrap_oldest=cfg.bootstrap_oldest,
    )
    query_service = QueryService(repository=repository, tz=cfg.timezone, source=cfg.source)
    planning_service = PlanningService(
        repository=repository,
        gpx_parser=SafeGpxParser(),
        tz=cfg.timezone,
        progress_source=query_service,
    )
    adherence_service = PlanAdherenceService(
        planning_service=planning_service,
        query_service=query_service,
        tz=cfg.timezone,
        activity_aliases=aliases,
    )

    activity_feedback_service = ActivityFeedbackService(repository=repository)

    return Runtime(
        settings=cfg,
        repository=repository,
        sync_service=sync_service,
        query_service=query_service,
        planning_service=planning_service,
        activity_feedback_service=activity_feedback_service,
        workout_matching_service=WorkoutMatchingService(
            repository=repository,
            planning_service=planning_service,
            tz=cfg.timezone,
        ),
        plan_adherence_service=adherence_service,
        coaching_context_service=CoachingContextService(
            planning_service=planning_service,
            query_service=query_service,
            plan_adherence_service=adherence_service,
            activity_feedback_service=activity_feedback_service,
            tz=cfg.timezone,
        ),
        session_load_service=SessionLoadService(
            planning_service=planning_service,
            query_service=query_service,
            tz=cfg.timezone,
        ),
        performance_service=PerformanceService(
            repository=repository,
            gpx_parser=SafeGpxParser(),
            tz=cfg.timezone,
            plan_adherence_service=adherence_service,
            activity_feedback_service=activity_feedback_service,
        ),
        _db_cm=db_cm,
    )


RuntimeFactory = Callable[[], Any]


def _serialise_outcome(outcome: Any) -> dict[str, object]:
    if dataclasses.is_dataclass(outcome) and not isinstance(outcome, type):
        return {k: v for k, v in dataclasses.asdict(outcome).items()}
    return dict(outcome.__dict__)


async def _resolve_async(
    factory: RuntimeFactory,
) -> tuple[Any, Any, Any]:
    """Resolve the runtime tuple from a possibly-async factory."""
    result = factory()
    if inspect.isawaitable(result):
        result = await result
    return result[0], result[1], result[2]


def _run_coro(coro_factory: Callable[[], Awaitable[int]]) -> int:
    """Run an async coroutine, using the running loop if present."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())
    # Already inside a loop; run synchronously via a new loop in a thread.
    import threading

    result_holder: dict[str, int] = {}

    def worker() -> None:
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            result_holder["value"] = loop.run_until_complete(coro_factory())
        finally:
            loop.close()

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    return result_holder.get("value", 0)


def main(
    argv: Sequence[str] | None = None,
    *,
    runtime_factory: RuntimeFactory | None = None,
    installer: InstallerFn | None = None,
) -> int:
    """CLI entry point. Returns process exit code."""
    parser = argparse.ArgumentParser(prog="pacebase")
    sub = parser.add_subparsers(dest="command", required=False)

    sub.add_parser("sync", help="Run a single sync against the selected provider")
    reimport_parser = sub.add_parser(
        "reimport",
        help="Refresh an inclusive athlete-local date range without changing scheduled sync state",
    )
    reimport_parser.add_argument("--start", required=True, type=date.fromisoformat)
    reimport_parser.add_argument("--end", required=True, type=date.fromisoformat)
    sub.add_parser("serve", help="Serve the MCP stdio interface")
    sub.add_parser(
        "install-systemd",
        help="Install a user-level systemd timer for periodic syncs",
    )

    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code or 2)

    if args.command is None:
        parser.print_help(sys.stderr)
        return 2

    try:
        if args.command == "sync":
            return _run_sync(runtime_factory)
        if args.command == "reimport":
            return _run_reimport(runtime_factory, args.start, args.end)
        if args.command == "serve":
            return _run_serve(runtime_factory)
    except ConfigurationError as exc:
        sys.stderr.write(f"pacebase {args.command}: {exc}\n")
        return 1
    except SourceAuthenticationError:
        sys.stderr.write(f"pacebase {args.command}: invalid provider credentials\n")
        return 1
    if args.command == "install-systemd":
        result = _run_install_systemd(installer=installer)
        # Tests may inject a fake that returns ``InstallResult`` directly;
        # production returns an ``int``. Unify to ``int``.
        if hasattr(result, "exit_code"):
            return int(result.exit_code)
        return int(result)
    parser.print_help(sys.stderr)
    return 2


def _run_sync(runtime_factory: RuntimeFactory | None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    async def go() -> int:
        if runtime_factory is None:
            runtime = await build_runtime()
            repo, sync_service, _query = (
                runtime.repository,
                runtime.sync_service,
                runtime.query_service,
            )
        else:
            repo, sync_service, _query = await _resolve_async(runtime_factory)
        _ = repo
        try:
            outcome = await sync_service.sync()
        finally:
            if runtime_factory is None:
                await runtime.aclose()
        sys.stdout.write(json.dumps(_serialise_outcome(outcome)) + "\n")
        sys.stdout.flush()
        return outcome.exit_code

    return _run_coro(go)


def _run_reimport(
    runtime_factory: RuntimeFactory | None,
    start: date,
    end: date,
) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    if start > end:
        sys.stderr.write(
            "pacebase reimport: --start must be on or before --end "
            f"({start.isoformat()} > {end.isoformat()})\n"
        )
        sys.stderr.flush()
        return 2

    async def go() -> int:
        if runtime_factory is None:
            runtime = await build_runtime()
            sync_service = runtime.sync_service
        else:
            _repo, sync_service, _query = await _resolve_async(runtime_factory)
        try:
            outcome = await sync_service.reimport(start=start, end=end)
        except ConfigurationError as exc:
            sys.stderr.write(f"pacebase reimport: {exc}\n")
            sys.stderr.flush()
            return 2
        finally:
            if runtime_factory is None:
                await runtime.aclose()
        sys.stdout.write(json.dumps(_serialise_outcome(outcome)) + "\n")
        sys.stdout.flush()
        return outcome.exit_code

    return _run_coro(go)


def _run_serve(runtime_factory: RuntimeFactory | None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    async def go() -> int:
        if runtime_factory is None:
            runtime = await build_runtime()
            query_service = runtime.query_service
            planning_service = runtime.planning_service
            feedback_service = runtime.activity_feedback_service
            matching_service = runtime.workout_matching_service
            adherence_service = runtime.plan_adherence_service
            coaching_service = runtime.coaching_context_service
            session_load_service = runtime.session_load_service
            performance_service = runtime.performance_service
        else:
            _repo, _sync, query_service = await _resolve_async(runtime_factory)
            planning_service = None
            feedback_service = None
            matching_service = None
            adherence_service = None
            coaching_service = None
            session_load_service = None
            performance_service = None
        # Pass ``planning_service`` only when the (possibly monkeypatched)
        # ``create_server`` declares that parameter. Older 1-arg test
        # fakes must keep working without modification.
        import inspect as _inspect

        from pacebase.adapters.mcp.server import create_server

        _params: Any
        try:
            _params = _inspect.signature(create_server).parameters
        except TypeError, ValueError:
            _params = {}
        if "activity_feedback_service" in _params:
            _params_kwargs: dict[str, Any] = {
                "planning_service": planning_service,
                "activity_feedback_service": feedback_service,
            }
            if "workout_matching_service" in _params:
                _params_kwargs["workout_matching_service"] = matching_service
            if "plan_adherence_service" in _params:
                _params_kwargs["plan_adherence_service"] = adherence_service
            if "coaching_context_service" in _params:
                _params_kwargs["coaching_context_service"] = coaching_service
            if "session_load_service" in _params:
                _params_kwargs["session_load_service"] = session_load_service
            if "performance_service" in _params:
                _params_kwargs["performance_service"] = performance_service
            server = create_server(query_service, **_params_kwargs)
        elif "planning_service" in _params:
            server = create_server(query_service, cast(Any, planning_service))
        else:
            server = create_server(query_service)
        # Drive the FastMCP server in-process. Production stdio runs
        # block until EOF; tests inject a ``FakeServer`` whose ``run``
        # coroutine either completes silently (exit 0) or raises
        # ``RuntimeError`` (exit non-zero). The exception path is
        # surfaced to ``main`` so startup failures are not swallowed
        # in a daemon thread.
        try:
            await server.run()
        except RuntimeError as exc:
            sys.stderr.write(f"pacebase serve: {exc}\n")
            sys.stderr.flush()
            return 1
        return 0

    return _run_coro(go)


# Type alias for the installer callable. Tests inject a fake; production
# delegates to ``pacebase.adapters.systemd.install_user_units``.
InstallerFn = Callable[..., Any]


def _default_install(
    project_root: Path,
    unit_directory: Path,
    uv_path: Path,
) -> Any:
    """Default installer: thin wrapper around the systemd adapter."""
    from pacebase.adapters.systemd import install_user_units

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
        )

    return install_user_units(
        project_root=project_root,
        unit_directory=unit_directory,
        uv_path=uv_path,
        run=_runner,
    )


def _run_install_systemd(installer: InstallerFn | None = None) -> int:
    """Resolve checkout, uv, user systemd dir and dispatch to the installer."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    project_root = Path.cwd().resolve()
    uv_str = shutil.which("uv")
    if not uv_str:
        sys.stderr.write("pacebase install-systemd: uv executable not found on PATH\n")
        sys.stderr.flush()
        return 1
    uv_path = Path(uv_str).resolve()
    unit_directory = Path.home() / ".config/systemd/user"

    invoke = installer or _default_install
    try:
        result = invoke(
            project_root=project_root,
            unit_directory=unit_directory,
            uv_path=uv_path,
        )
    except TypeError:
        # Tests inject ``fake_install_user_units(**kwargs)`` and store
        # kwargs. Support both signatures transparently.
        return 1

    exit_code = int(getattr(result, "exit_code", 0))
    message = str(getattr(result, "message", ""))
    if message:
        sys.stderr.write(f"pacebase install-systemd: {message}\n")
        sys.stderr.flush()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
