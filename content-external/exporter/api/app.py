"""FastAPI surface for the content-external exporter.

Settings are built once in the lifespan and stashed on app.state. Handlers
receive them via Depends; services built by later stages receive them as
constructor arguments. Nothing imports a settings object from
exporter.api.config — there isn't one.

POST /export_agency_async is the production surface (F9): G1's cron step
calls it, and it starts the export in its own process and returns at once,
as cleaning/api/app.py's /clean_source_async does — but with a spawned
process and at most one live export child; see the handler. The CLI
(python -m exporter.run_sync) is an operations tool beside it.

POST /drain_deletions (J1) and POST /reconcile_async (J4) start Stage J's
deletion operations the same way, sharing the one-live-child bound with the
export. Both default to their non-destructive form — a dry drain, a
report-only reconcile — until DRAIN_DELETES_ENABLED / RECONCILE_REPAIR_ENABLED
say otherwise. A purge has no route at all (J8); it is
`python -m exporter.run_ops purge`, an operator's act.

The hourly export is this service's own timer (services/export_schedule.py),
started in the lifespan, not a CronManager job: it must not fire at all while
the chatbot's LLM module toggle is ON, and CronManager cannot pause a job.
The timer follows the toggle by polling CKB's pipeline/content-export-status.
POST /schedule/start and /schedule/stop are a manual re-check only, called by
CKB's pipeline/content-export-sync when an operator runs it.
"""

import multiprocessing
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Request

from exporter.api.config import (
    ConfigurationError,
    Settings,
    assert_memory_budget,
    assert_work_dir_usable,
    load_settings,
    log_redacted_config,
    warn_on_unconfigured_destination,
)
from exporter.api.models import (
    DrainRequest,
    ExportRequest,
    ExportScheduleSummary,
    ExportStarted,
    HealthResponse,
    LastRunSummary,
    OperationRequest,
    OperationStarted,
)
from exporter.api.service_keys import require_service_key
from exporter.services.agency_guard import (
    MultipleAgenciesError,
    check_single_agency_at_startup,
)
from exporter.services.operations import (
    AnyReport,
    DrainReport,
    OperationStateStore,
    ReconcileReport,
    log_operation_outcome,
)
from exporter.services.export_schedule import (
    ExportSchedule,
    RuuterScheduleClient,
    ScheduleStatus,
)
from exporter.services.run_log import log_run_outcome
from exporter.services.run_state import RunStateStore, utc_now_iso
from exporter.worker.tasks import (
    ExportTask,
    OperationTask,
    configure_logging,
    new_run_id,
    run_export_process,
    run_operation_process,
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Fail fast, then serve.

    If anything here raises, uvicorn logs "Application startup failed" and
    exits non-zero — compose shows Exited, Kubernetes shows CrashLoopBackOff.
    That is deliberate and not a 503 /health: with a probe, a 503-forever pod
    still sits Running and 1/1, green in `kubectl get pods`, doing nothing.
    That is exactly the silent-permanent-failure mode A15 exists to kill.
    """
    # Must come first. uvicorn attaches no handler to the ROOT logger, so
    # without this the INFO config echo below falls through to
    # logging.lastResort, which only emits at WARNING — the echo would be
    # silently dropped and this would ship looking correct.
    configure_logging()

    # Order matters: cheapest and most certain first, so a misconfiguration is
    # reported by the check that can name it rather than by a later one that
    # merely trips over it.
    settings = load_settings()  # A12's sink/manifest-store matrix
    log_redacted_config(settings)
    warn_on_unconfigured_destination(settings)  # warns only; runs refuse later
    work_dir = assert_work_dir_usable(settings)  # A14's exclusive-flock self-test
    assert_memory_budget(settings)  # A16

    # A17, last: the only check here that makes a network call, and the only
    # one that tolerates its own failure. MultipleAgenciesError is translated
    # rather than raised directly, so every startup refusal this service can
    # produce is a ConfigurationError.
    try:
        check_single_agency_at_startup(settings)
    except MultipleAgenciesError as exc:
        raise ConfigurationError(str(exc)) from exc

    app.state.settings = settings
    # Built on the RESOLVED path, not settings.content_work_dir: A14 already
    # followed the symlinks and re-applied rule 1 to the real directory, and
    # the last-run record must land in the same place a spawned export child or
    # the run_sync CLI will write it.
    app.state.run_state = RunStateStore(work_dir)
    # The export child gets the same resolved path, for the same reason.
    app.state.work_dir = work_dir

    # Last, once everything it may call back into is in place. It asks CKB
    # for the toggle on its own thread, so startup never waits on Ruuter.
    schedule = build_export_schedule(settings)
    app.state.export_schedule = schedule
    schedule.start()
    try:
        yield
    finally:
        schedule.shutdown()


def build_export_schedule(settings: Settings) -> ExportSchedule:
    """The export timer, over CKB's Ruuter-internal. A function so tests can
    put a fake CKB behind it."""
    return ExportSchedule(
        RuuterScheduleClient(
            settings.ckb_ruuter_internal, settings.content_external_service_key
        ),
        interval_seconds=settings.export_schedule_interval_seconds,
        poll_seconds=settings.export_schedule_poll_seconds,
    )


app = FastAPI(title="Content External Exporter", version="0.1.0", lifespan=lifespan)

# Spawn, not the Linux default fork. The endpoint is a sync handler, so it
# runs on a threadpool thread, and forking a multithreaded process copies
# whatever locks the other threads hold at that instant — a logging handler's,
# say — into a child with no thread left to release them. Spawn starts a
# clean interpreter; ExportTask, Settings and Path all pickle.
_PROCESS_CONTEXT = multiprocessing.get_context("spawn")

# Sync handlers run concurrently on the threadpool; this makes the endpoint's
# check-then-start one step, so two requests cannot both find no live child.
_START_LOCK = threading.Lock()


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_run_state(request: Request) -> RunStateStore:
    store: RunStateStore = request.app.state.run_state
    return store


def get_work_dir(request: Request) -> Path:
    work_dir: Path = request.app.state.work_dir
    return work_dir


def get_export_schedule(request: Request) -> ExportSchedule:
    schedule: ExportSchedule = request.app.state.export_schedule
    return schedule


def _schedule_summary(status: ScheduleStatus) -> ExportScheduleSummary:
    return ExportScheduleSummary(**asdict(status))


# Every endpoint but /health checks the caller's key first
# (exporter/api/service_keys.py).
_KEY_CHECK = [Depends(require_service_key)]


@app.post("/schedule/start", dependencies=_KEY_CHECK)
def schedule_start(
    schedule: Annotated[ExportSchedule, Depends(get_export_schedule)],
) -> ExportScheduleSummary:
    """The toggle is OFF: export now, then every interval.

    Called by CKB's pipeline/content-export-sync after its gate said run,
    when an operator wants a toggle change applied before the next poll.
    Repeating it while already active changes nothing. It cannot cause an
    export while the toggle is ON: every tick asks CKB's gate again, and a
    tick the gate skips with llm_module_active stops the timer."""
    return _schedule_summary(schedule.activate("ckb_sync"))


@app.post("/schedule/stop", dependencies=_KEY_CHECK)
def schedule_stop(
    schedule: Annotated[ExportSchedule, Depends(get_export_schedule)],
) -> ExportScheduleSummary:
    """The toggle is ON: no more ticks until /schedule/start or a poll that
    reads it OFF. An export already running finishes; nothing is cancelled."""
    return _schedule_summary(schedule.deactivate("ckb_sync"))


@app.post("/export_agency_async", dependencies=_KEY_CHECK)
def export_agency_async(
    request: Request,
    body: ExportRequest,
    settings: Annotated[Settings, Depends(get_settings)],
    work_dir: Annotated[Path, Depends(get_work_dir)],
    run_state: Annotated[RunStateStore, Depends(get_run_state)],
) -> ExportStarted:
    """Start one export in its own process and return immediately (F9).

    The run lock, taken by the child, stays the only authority on `busy`.
    What this adds is a bound: while the export child this process last
    started is still alive, a new request starts nothing and records `busy`
    here. Without it a cron misfire or a retry storm piles up children, each
    making the run-start agency check (with backoff) before finding the lock
    held. It is not a second answer to "may this run": it never touches the
    lock, so it cannot take it from a child, and a child started after a
    check that said "free" still meets the lock.
    """
    task = ExportTask(
        agency_id=body.agency_base_id,
        run_id=body.run_id or new_run_id(),
        force=body.force,
    )
    with _START_LOCK:
        return _start_export(request, task, settings, work_dir, run_state)


def _child_running(request: Request) -> bool:
    """Whether the child this process last started — an export, a drain or a
    reconcile — is still alive. One live child at a time, of any kind: they
    all take the same run lock, so a second could only report `busy`."""
    # Reaps finished children, which would otherwise linger as zombies
    # between hourly ticks.
    multiprocessing.active_children()
    running: BaseProcess | None = getattr(request.app.state, "child_process", None)
    return running is not None and running.is_alive()


def _start_export(
    request: Request,
    task: ExportTask,
    settings: Settings,
    work_dir: Path,
    run_state: RunStateStore,
) -> ExportStarted:
    if _child_running(request):
        log_run_outcome(
            outcome="busy",
            run_id=task.run_id,
            agency_id=task.agency_id,
            sink=settings.sink_id,
            duration_seconds=0.0,
        )
        run_state.record(
            outcome="busy",
            run_id=task.run_id,
            agency_id=task.agency_id,
            duration_seconds=0.0,
        )
        return ExportStarted(
            status="busy", agency_base_id=task.agency_id, run_id=task.run_id
        )

    process = _PROCESS_CONTEXT.Process(
        target=run_export_process, args=(task, settings, work_dir)
    )
    process.start()
    request.app.state.child_process = process
    return ExportStarted(
        status="started", agency_base_id=task.agency_id, run_id=task.run_id
    )


@app.post("/drain_deletions", dependencies=_KEY_CHECK)
def drain_deletions(
    request: Request,
    body: DrainRequest,
    settings: Annotated[Settings, Depends(get_settings)],
    work_dir: Annotated[Path, Depends(get_work_dir)],
) -> OperationStarted:
    """Start one drain (J1) in its own process and return immediately.

    Dry unless DRAIN_DELETES_ENABLED is set (J2): the body can ask for a dry
    run, never for a real one the deployment has not enabled. The schedule
    that calls this (J3) lands with Stage G's export cron."""
    task = OperationTask(
        operation="drain",
        agency_id=body.agency_base_id,
        run_id=body.run_id or new_run_id(),
        dry_run=body.dry_run or not settings.drain_deletes_enabled,
    )
    with _START_LOCK:
        return _start_operation(request, task, settings, work_dir)


@app.post("/reconcile_async", dependencies=_KEY_CHECK)
def reconcile_async(
    request: Request,
    body: OperationRequest,
    settings: Annotated[Settings, Depends(get_settings)],
    work_dir: Annotated[Path, Depends(get_work_dir)],
) -> OperationStarted:
    """Start one reconcile (J4) in its own process and return immediately.

    Repairs orphaned tails (J5) only when RECONCILE_REPAIR_ENABLED is set;
    the body has no say. The daily schedule (J6) lands with Stage G.

    There is deliberately no purge route (J8): a purge is an operator's act
    at the CLI, and an endpoint is something a schedule can call."""
    task = OperationTask(
        operation="reconcile",
        agency_id=body.agency_base_id,
        run_id=body.run_id or new_run_id(),
        repair=settings.reconcile_repair_enabled,
    )
    with _START_LOCK:
        return _start_operation(request, task, settings, work_dir)


def _start_operation(
    request: Request, task: OperationTask, settings: Settings, work_dir: Path
) -> OperationStarted:
    if task.operation == "purge":
        raise ValueError("a purge is never started over HTTP (J8)")
    if _child_running(request):
        busy: AnyReport
        now = utc_now_iso()
        if task.operation == "drain":
            busy = DrainReport(
                run_id=task.run_id,
                agency_id=task.agency_id,
                sink_id=settings.sink_id,
                outcome="busy",
                started_at=now,
                finished_at=now,
                dry_run=task.dry_run,
            )
        else:
            busy = ReconcileReport(
                run_id=task.run_id,
                agency_id=task.agency_id,
                sink_id=settings.sink_id,
                outcome="busy",
                started_at=now,
                finished_at=now,
                repair=task.repair,
            )
        log_operation_outcome(task.operation, busy)
        OperationStateStore(work_dir, task.operation).record(busy)
        return OperationStarted(
            status="busy",
            operation=task.operation,
            agency_base_id=task.agency_id,
            run_id=task.run_id,
        )

    process = _PROCESS_CONTEXT.Process(
        target=run_operation_process, args=(task, settings, work_dir)
    )
    process.start()
    request.app.state.child_process = process
    return OperationStarted(
        status="started",
        operation=task.operation,
        agency_base_id=task.agency_id,
        run_id=task.run_id,
    )


@app.get("/health")
def health(
    settings: Annotated[Settings, Depends(get_settings)],
    run_state: Annotated[RunStateStore, Depends(get_run_state)],
    work_dir: Annotated[Path, Depends(get_work_dir)],
    schedule: Annotated[ExportSchedule, Depends(get_export_schedule)],
) -> HealthResponse:
    """Liveness, configuration identity, and the last run's outcome.

    Always 200 while the process is serving, and a failed last run
    deliberately does NOT become a non-200. A liveness probe would then
    restart the pod, which fixes neither a wrong base URL nor a rotated
    credential, and the resulting CrashLoopBackOff would hide the one log line
    that says why. `last_run.outcome` is where a failure is visible; the
    status code is about whether the process is serving.

    Sync `def`, not `async def`, matching cleaning/api/app.py: FastAPI runs
    sync handlers in a threadpool, so the long-running export handler Stage F
    adds cannot starve the probe.
    """
    last_run = run_state.read()
    return HealthResponse(
        status="ok",
        sink=settings.content_sink,
        sink_id=settings.sink_id,
        store_backend=settings.content_external_store_backend,
        chunk_profile=settings.chunk_profile,
        work_dir=settings.content_work_dir,
        last_run=LastRunSummary(**asdict(last_run)) if last_run else None,
        last_drain=OperationStateStore(work_dir, "drain").read(),
        last_reconcile=OperationStateStore(work_dir, "reconcile").read(),
        export_schedule=_schedule_summary(schedule.status()),
    )
