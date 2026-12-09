"""Pydantic models for the API boundary only.

Plain dataclasses are the house style everywhere under core/ (B2); pydantic
stays at the edge, which is here.

Contract rule for /health: ADDITIVE ONLY. Every field A15 or a later stage
adds must be optional with a default, so an alert rule or a probe written
against today's response keeps working. Nothing here is ever removed or
retyped.
"""

from typing import Literal

from pydantic import BaseModel, field_validator

from exporter.core.ids import validate_segment


class LastRunSummary(BaseModel):
    """The last terminal run, as recorded on CONTENT_WORK_DIR.

    None until a run completes, which is honest rather than optimistic — an
    hourly job that has never run is not the same as one that ran and
    succeeded.

    The five original fields are unchanged from the shape declared before A15,
    which is what the contract rule above bought. A15 added the two counters,
    both optional with defaults.

    The source of truth is exporter/services/run_state.py's LastRun, a plain
    dataclass; this is its rendering at the API boundary. The outcome Literal
    is duplicated between the two on purpose — pydantic belongs at the edge
    and services/ must not import api/ — and a test asserts they agree.
    """

    outcome: Literal["success", "unchanged", "busy", "failed"]
    run_id: str
    agency_id: str
    finished_at: str
    duration_seconds: float
    # A15. Here rather than computed by a monitoring surface because the
    # agreed alert threshold is "two consecutive failed, or no success in 6
    # hours" — one failure is the design working — and because G9 requires
    # consecutive `busy` outcomes to be counted rather than discarded. A run
    # that reports `busy` every tick means the export is taking longer than
    # the cron interval, at which point detection latency is no longer bounded
    # by that interval and genuine lock contention is indistinguishable from
    # normal operation.
    consecutive_failures: int = 0
    consecutive_busy: int = 0
    # F12. The exception class name behind a `failed` outcome, never its
    # message: this endpoint is unauthenticated.
    error_type: str | None = None
    # F20. Whether the last run classified every row; null when unknown. A
    # `success` with false is a --limit run: the watermark was withheld, and
    # no sweep may treat that run as having seen the corpus.
    run_observed_full_corpus: bool | None = None
    # L10. The stale sweep's result, the same value as the run line's
    # `stale_sweep=`: disabled / not_run / refused / not_supported / failed /
    # done. `failed` means the commit stood but the sweep did not; null when
    # unknown.
    stale_sweep: str | None = None
    stale_swept_count: int = 0
    # L18. null when no re-chunk was pending; proceeded / accepted / refused.
    # `refused` repeats every tick until the re-chunk is run by hand
    # (RUNBOOK: changing chunk geometry on the llm-module sink).
    rechunk: str | None = None
    # The run line's `indexer_trigger=`: disabled / not_needed / pending /
    # triggered / already_running / failed. The last two stay pending and the
    # next run asks again; null when unknown.
    indexer_trigger: str | None = None
    # Documents still in the earlier object-store layout after the last run,
    # the run line's `legacy_layout_waiting=`. Non-zero for more than a few
    # runs means a document cannot republish (in review, held by a guard);
    # the run's WARNING line names them.
    legacy_layout_waiting_count: int = 0


class ExportScheduleSummary(BaseModel):
    """The export timer (services/export_schedule.py): `unknown` until CKB
    has said whether the chatbot's LLM module toggle is OFF, `active` while
    it is (exporting every interval_seconds), `inactive` while it is ON.

    The rendering at the API boundary of the service's ScheduleStatus, kept
    apart from it for the same reason LastRunSummary is."""

    state: Literal["unknown", "active", "inactive"]
    interval_seconds: float
    changed_at: str | None = None
    change_reason: str | None = None
    last_tick_at: str | None = None
    # `started` / `busy`, the gate's skip reason, or `no_agency`; a failed
    # tick is `unreachable` (Ruuter did not answer) or `http_<status>` (it
    # answered with a failed flow: 300 on the chart's image, 500 locally).
    last_tick_result: str | None = None
    poll_interval_seconds: float
    # The last read of the toggle, at startup or by a poll: the gate's reason
    # (llm_module_inactive, llm_module_active, ...), or `unreachable`. While
    # the state is `unknown` it says why.
    last_poll_at: str | None = None
    last_poll_result: str | None = None
    # Ticks in a row that failed (last_tick_result `unreachable` or `http_*`); 0
    # once one is answered. While above 0 the next tick is a retry, sooner
    # than the interval.
    consecutive_tick_failures: int = 0
    # When the next tick is due; null unless the state is `active`.
    next_tick_at: str | None = None


class HealthResponse(BaseModel):
    """Liveness plus configuration identity.

    Deliberately excluded: external_s3_endpoint_url, any bucket or container
    name, llm_module_base_url, anything from Vault. /health is unauthenticated
    on bykstack. The fields below are the ones content-external/README.md
    already promises an operator ("Check CONTENT_SINK ... or GET /health"),
    and none of them addresses a destination. `sink_id` names one without
    addressing it: on the llm_module sink it carries the collection (L19), so
    at a cutover swap or rollback an operator can see which collection this
    deployment writes to — the same value the run line and the manifest carry.
    """

    status: Literal["ok"]
    sink: str
    sink_id: str
    store_backend: str
    chunk_profile: str
    work_dir: str
    last_run: LastRunSummary | None = None
    # Stage J. The last drain's and reconcile's outcome and counts, as their
    # `content-external drain|reconcile` line carries them; null until one
    # has run. Kept apart from last_run, whose streaks A15's alert reads.
    last_drain: dict[str, str | int | float | bool | None] | None = None
    last_reconcile: dict[str, str | int | float | bool | None] | None = None
    # Additive: the export timer, which runs only while the toggle is OFF.
    export_schedule: ExportScheduleSummary | None = None


class ExportRequest(BaseModel):
    """POST /export_agency_async's body, as G1's Ruuter step sends it.

    Both ids become path segments — the agency id in every key, the run id in
    the deletion journal's filename — so a value that would escape its folder
    ("../x", "a/b") is a 422 here, before any process starts.
    """

    agency_base_id: str
    # Generated when absent: the cron trigger need not invent one.
    run_id: str | None = None
    # Bypasses Gate 1 once E4 builds it; echoed in the report until then.
    force: bool = False

    @field_validator("agency_base_id")
    @classmethod
    def _check_agency(cls, value: str) -> str:
        return validate_segment("agency_base_id", value)

    @field_validator("run_id")
    @classmethod
    def _check_run_id(cls, value: str | None) -> str | None:
        return None if value is None else validate_segment("run_id", value)


class ExportStarted(BaseModel):
    """`started`: the export is running in its own process. Its outcome is
    not here: it lands in /health's last_run and the `content-external run`
    log line, and a started export can still turn out `busy` at the run lock.

    `busy`: the export this service started last is still running, so
    nothing was started and `busy` was recorded as that run's outcome. The
    caller treats both the same way; the next tick is the retry."""

    status: Literal["started", "busy"]
    agency_base_id: str
    run_id: str


class OperationRequest(BaseModel):
    """POST /reconcile_async's body. Only the agency and, optionally, the run
    id: whether to repair is the deployment's setting, never the caller's."""

    agency_base_id: str
    run_id: str | None = None

    @field_validator("agency_base_id")
    @classmethod
    def _check_agency(cls, value: str) -> str:
        return validate_segment("agency_base_id", value)

    @field_validator("run_id")
    @classmethod
    def _check_run_id(cls, value: str | None) -> str | None:
        return None if value is None else validate_segment("run_id", value)


class DrainRequest(OperationRequest):
    """POST /drain_deletions' body. `dry_run` can only make the drain less
    destructive: with DRAIN_DELETES_ENABLED unset it is dry regardless (J2)."""

    dry_run: bool = False


class OperationStarted(BaseModel):
    """As ExportStarted, for a drain or a reconcile. The outcome lands in
    /health's last_drain / last_reconcile and the operation's log line."""

    status: Literal["started", "busy"]
    operation: Literal["drain", "reconcile"]
    agency_base_id: str
    run_id: str
