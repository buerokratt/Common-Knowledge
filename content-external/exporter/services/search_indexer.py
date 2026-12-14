"""Run the Azure AI Search indexer once a run has changed the container.

WHY. The export, the drain, the purge and reconcile's repair end once the
blobs are written or deleted, but the search index over the container only
follows once its indexer runs. Without this, an operator ran it by hand or
waited for its own schedule. Now every run that changed a blob asks Azure to
run the indexer (POST /indexers/{name}/run), and the index catches up within
one indexer pass.

A PENDING MARKER, SO A MISSED TRIGGER IS RETRIED. A run that changed the
container writes `{CONTENT_WORK_DIR}/indexer_trigger_pending` before it asks
Azure anything, and only a 202 removes it. So a trigger that failed (Vault or
the search service unreachable, a refused key) or met an indexer already
running (409: that pass may have listed the container before this run wrote
to it) stays pending, and the next run, even an `unchanged` export, asks
again. A run that failed after changing blobs only marks the need: the next
run that completes triggers. The marker lives beside the run lock on the
durable work volume, and every caller holds that lock, so two runs never
race on it.

NEVER CHANGES A RUN'S OUTCOME. The trigger is a side step after the work, like
the stale sweep: every failure is caught, logged once by type and sanitised
message, and reported as the run's `indexer_trigger=` field.

WHAT IT NEVER LOGS (F13): the admin key, the request's headers or the
response body. The service name and indexer name are configuration, not
secrets, and may appear.

The secrets are read from Vault on every trigger and never cached, so a
rotated admin key is picked up without a restart. The address is
AZURE_SEARCH_ENDPOINT from constants.ini, a template whose `{service_name}`
is filled from the secret: no endpoint lives in code. The service never reads
Settings; exporter/worker/wiring.py builds it.
"""

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import requests
from pydantic import SecretStr

from exporter.core.redaction import sanitize_sensitive_text
from exporter.services.backoff import (
    BackoffPolicy,
    is_retryable_http,
    retry_with_backoff,
)
from exporter.services.run_state import utc_now_iso

__all__ = [
    "AZURE_SEARCH_API_VERSION",
    "INDEXER_LOG_PREFIX",
    "INDEXER_TRIGGER_DISABLED",
    "PENDING_MARKER_FILENAME",
    "SERVICE_NAME_PLACEHOLDER",
    "TRIGGER_POLICY",
    "IndexerTrigger",
    "IndexerTriggerOutcome",
    "SearchIndexerSecrets",
]

logger = logging.getLogger(__name__)

# Grep this, beside `content-external run` (A15).
INDEXER_LOG_PREFIX = "content-external indexer"

# The Azure AI Search REST API version the run request is sent with: the
# current GA version. A protocol constant, not an endpoint.
AZURE_SEARCH_API_VERSION = "2024-07-01"

# The token in AZURE_SEARCH_ENDPOINT the secret's service_name replaces. An
# endpoint without it is used as it stands (a sovereign cloud's full host, a
# test double).
SERVICE_NAME_PLACEHOLDER = "{service_name}"

PENDING_MARKER_FILENAME = "indexer_trigger_pending"

# (connect, read) seconds. Azure answers a run request at once — the indexer
# runs asynchronously — so a slow answer is a fault, and the caller holds the
# run lock while it waits.
_TIMEOUT = (5.0, 30.0)

# 429 and 5xx are retried, briefly: the run lock is held meanwhile, and a
# trigger that still fails stays pending for the next run anyway.
TRIGGER_POLICY = BackoffPolicy(
    max_attempts=4, base_delay=1.0, max_delay=8.0, max_retry_after=30.0
)

_ALREADY_RUNNING = 409

# What the trigger came to, as the run line's and the report's
# `indexer_trigger=`:
#   disabled        — AZURE_SEARCH_VAULT_SECRET_PATH is unset (the default)
#   not_needed      — nothing changed and nothing was pending
#   pending         — marked; the run failed, so the next completed run asks
#   triggered       — Azure accepted the run request (202); marker cleared
#   already_running — 409; the marker stays, the next run asks again
#   failed          — anything else; the marker stays, the next run asks again
IndexerTriggerOutcome = Literal[
    "disabled", "not_needed", "pending", "triggered", "already_running", "failed"
]
INDEXER_TRIGGER_DISABLED: IndexerTriggerOutcome = "disabled"


@dataclass(frozen=True)
class SearchIndexerSecrets:
    """What the Vault secret holds. Built by
    exporter/api/config.py:fetch_search_indexer_secrets, which validates
    both names before they reach a URL."""

    service_name: str
    indexer_name: str
    admin_key: SecretStr = field(repr=False)


PostFn = Callable[..., requests.Response]


class IndexerTrigger:
    """Asks Azure AI Search to run one indexer, at most once per run."""

    def __init__(
        self,
        *,
        secrets: Callable[[], SearchIndexerSecrets],
        endpoint_template: str,
        work_dir: Path,
        api_version: str = AZURE_SEARCH_API_VERSION,
        post: PostFn = requests.post,
        policy: BackoffPolicy = TRIGGER_POLICY,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not endpoint_template.startswith("https://"):
            # The request carries the admin key in a header; over http:// it
            # would leave in the clear before Azure could refuse it.
            raise ValueError(
                "AZURE_SEARCH_ENDPOINT must be an https:// URL: it is sent the "
                "search service's admin key"
            )
        self._secrets = secrets
        self._endpoint_template = endpoint_template
        self._marker = work_dir / PENDING_MARKER_FILENAME
        self._api_version = api_version
        self._post = post
        self._policy = policy
        self._sleep = sleep

    @property
    def marker_path(self) -> Path:
        return self._marker

    def pending(self) -> bool:
        """True while a change has not yet been followed by a 202."""
        return self._marker.exists()

    def after_run(
        self, run_id: str, *, changed: bool, committed: bool
    ) -> IndexerTriggerOutcome:
        """Mark the need when `changed`, then trigger when anything is
        pending and the run `committed`. Never raises."""
        try:
            return self._after_run(run_id, changed=changed, committed=committed)
        except Exception as exc:
            logger.warning(
                "%s run_id=%s outcome=failed error_type=%s: %s",
                INDEXER_LOG_PREFIX,
                run_id,
                type(exc).__name__,
                sanitize_sensitive_text(str(exc)),
            )
            return "failed"

    def _after_run(
        self, run_id: str, *, changed: bool, committed: bool
    ) -> IndexerTriggerOutcome:
        needed = self.pending()
        if changed:
            needed = True
            self._mark_pending(run_id)
        if not needed:
            return "not_needed"
        if not committed:
            logger.info(
                "%s run_id=%s outcome=pending: the run did not complete; the "
                "next one that does triggers the indexer",
                INDEXER_LOG_PREFIX,
                run_id,
            )
            return "pending"
        outcome = self._trigger(run_id)
        if outcome == "triggered":
            self._clear()
        return outcome

    def _trigger(self, run_id: str) -> IndexerTriggerOutcome:
        secrets = self._secrets()
        endpoint = self._endpoint_template.replace(
            SERVICE_NAME_PLACEHOLDER, secrets.service_name
        ).rstrip("/")
        url = f"{endpoint}/indexers/{quote(secrets.indexer_name, safe='')}/run"
        headers = {
            "api-key": secrets.admin_key.get_secret_value(),
            "Content-Length": "0",
        }

        def post() -> requests.Response:
            response = self._post(
                url,
                params={"api-version": self._api_version},
                headers=headers,
                timeout=_TIMEOUT,
                allow_redirects=False,
            )
            if response.status_code != _ALREADY_RUNNING:
                response.raise_for_status()
            return response

        try:
            response = retry_with_backoff(
                post,
                describe=f"run of indexer {secrets.indexer_name}",
                policy=self._policy,
                is_retryable=is_retryable_http,
                sleep=self._sleep,
            )
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "?"
            return self._failed(run_id, secrets.indexer_name, f"HTTP {status}")
        except requests.RequestException as exc:
            return self._failed(run_id, secrets.indexer_name, type(exc).__name__)

        status = response.status_code
        if status == _ALREADY_RUNNING:
            logger.info(
                "%s run_id=%s indexer=%s outcome=already_running: it stays "
                "pending, and the next run asks again",
                INDEXER_LOG_PREFIX,
                run_id,
                secrets.indexer_name,
            )
            return "already_running"
        if not 200 <= status < 300:
            # raise_for_status passes a 3xx, and redirects are not followed.
            return self._failed(run_id, secrets.indexer_name, f"HTTP {status}")
        logger.info(
            "%s run_id=%s indexer=%s outcome=triggered",
            INDEXER_LOG_PREFIX,
            run_id,
            secrets.indexer_name,
        )
        return "triggered"

    def _failed(self, run_id: str, indexer: str, reason: str) -> IndexerTriggerOutcome:
        logger.warning(
            "%s run_id=%s indexer=%s outcome=failed (%s): it stays pending, and "
            "the next run asks again",
            INDEXER_LOG_PREFIX,
            run_id,
            indexer,
            reason,
        )
        return "failed"

    def _mark_pending(self, run_id: str) -> None:
        """Atomic replace, so a crash leaves the old marker or the new one.
        A failure to write is logged, not raised: this run still triggers,
        only a failed trigger is then not retried."""
        directory = self._marker.parent
        tmp: str | None = None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=f".{self._marker.name}.", dir=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {"run_id": run_id, "marked_at": utc_now_iso()}, sort_keys=True
                    )
                )
            os.replace(tmp, self._marker)
        except OSError as exc:
            logger.warning(
                "%s run_id=%s: could not write the pending marker at %s (%s); a "
                "failed trigger will not be retried",
                INDEXER_LOG_PREFIX,
                run_id,
                self._marker,
                type(exc).__name__,
            )
            if tmp is not None:
                with suppress(OSError):
                    Path(tmp).unlink(missing_ok=True)

    def _clear(self) -> None:
        try:
            self._marker.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "%s: could not remove the pending marker at %s (%s); the next "
                "run triggers the indexer once more",
                INDEXER_LOG_PREFIX,
                self._marker,
                type(exc).__name__,
            )
