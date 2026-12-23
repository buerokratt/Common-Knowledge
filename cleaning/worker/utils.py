import contextlib
import datetime
import logging
import re
import shutil
from collections.abc import Iterator

import requests

from api.config import ruuter_internal_headers, settings
from api.models import EntityToClean

logger = logging.getLogger(__name__)

# error_type values sent to the run's error report (monitoring.source_run_page).
# A file that could not be cleaned at all:
ERROR_TYPE_CLEANING = "cleaning"
# A file that WAS cleaned, but only by recovering from errors on the way (e.g.
# an LLM outage answered by the BeautifulSoup fallback) -- kept apart so the
# report does not present a cleaned page as a missing one:
ERROR_TYPE_CLEANING_RECOVERED = "cleaning_recovered"

# error_message is part of a btree index on monitoring.source_run_page, and
# PostgreSQL rejects an index row over 2704 bytes -- so an over-long message
# makes the insert fail and the report entry is lost. The index row also holds
# the URL and the IDs, so the message is capped well below that limit, in
# bytes (non-ASCII text such as Estonian takes 2 bytes per character in UTF-8).
# The full message is still written to the cleaning log.
MAX_ERROR_MESSAGE_BYTES = 1500
_TRUNCATION_MARKER = " ... [truncated]"

# Query/form params commonly used to pass credentials or tokens.
_SENSITIVE_PARAM_NAMES = (
    "token",
    "api_key",
    "apikey",
    "password",
    "passwd",
    "pwd",
    "secret",
    "access_token",
    "auth",
    "session",
    "sessionid",
    "sid",
)

_USERINFO_RE = re.compile(r"://[^\s/@]+:[^\s/@]+@")
_AUTH_HEADER_RE = re.compile(
    r"(authorization[\"']?\s*[:=]\s*[\"']?(basic|bearer)\s+)\S+", re.IGNORECASE
)
_SENSITIVE_PARAM_RE = re.compile(
    r"([?&](?:" + "|".join(_SENSITIVE_PARAM_NAMES) + r")=)[^&\s\"'<>]+",
    re.IGNORECASE,
)


def sanitize_sensitive_text(text: str) -> str:
    """Redact credentials/tokens from a URL or error message before it is
    logged or sent to the backend (e.g. userinfo in a URL, Authorization
    headers appearing in exception text, credential-style query params)."""
    if not text:
        return text

    sanitized = _USERINFO_RE.sub("://[redacted]@", text)
    sanitized = _AUTH_HEADER_RE.sub(r"\1[redacted]", sanitized)
    sanitized = _SENSITIVE_PARAM_RE.sub(r"\1[redacted]", sanitized)
    return sanitized


def cap_error_message(message: str) -> str:
    """
    Cut *message* to at most MAX_ERROR_MESSAGE_BYTES of UTF-8, marking the
    cut, so it always fits the error report's index. Never splits a character.
    """
    encoded = message.encode("utf-8")
    if len(encoded) <= MAX_ERROR_MESSAGE_BYTES:
        return message
    limit = MAX_ERROR_MESSAGE_BYTES - len(_TRUNCATION_MARKER.encode("utf-8"))
    return encoded[:limit].decode("utf-8", errors="ignore") + _TRUNCATION_MARKER


def send_error(
    url: str,
    error_type: str,
    error_message: str,
    source_base_id: str,
    agency_base_id: str,
    source_run_report_base_id: str,
) -> None:
    scraped_at = datetime.datetime.now(datetime.UTC).isoformat()
    try:
        requests.post(
            f"{settings.ckb_ruuter_internal}/reports/logs/add",
            headers=ruuter_internal_headers(),
            json={
                "url": url,
                "scraped_at": scraped_at,
                "error_type": error_type,
                # Redact first, so a cut can never leave half a secret behind
                # the redaction patterns.
                "error_message": cap_error_message(
                    sanitize_sensitive_text(error_message)
                ),
                "source_base_id": source_base_id,
                "agency_base_id": agency_base_id,
                "source_run_report_base_id": source_run_report_base_id,
            },
            timeout=10,
        )
    except requests.RequestException as e:
        # Log locally — don't raise so the caller's cleanup still runs
        logger.error(f"[cleaning] failed to send error report: {e}")


@contextlib.contextmanager
def catch_error(entity: EntityToClean) -> Iterator[None]:
    """
    Context manager that catches any exception from a cleaning task,
    logs it, and reports it to Ruuter. Does NOT delete the working
    directory on failure — files remain available for retry/inspection.
    """
    try:
        yield
    except Exception as e:
        logger.error(f"[cleaning] {entity.url}: {e}")
        send_error(
            entity.url,
            ERROR_TYPE_CLEANING,
            str(e),
            entity.source_base_id,
            entity.agency_base_id,
            entity.source_run_report_base_id,
        )
        raise


def cleanup_directory(entity: EntityToClean) -> None:
    """
    Called explicitly by tasks.py only after all uploads are confirmed.
    Keeping this separate from catch_error means a failed upload does NOT
    delete the working directory — files remain available for retry.

    Set SKIP_CLEANUP=true in the environment to disable deletion (used in tests
    so that test assertions can read output files after the task completes).
    """
    import os

    if os.environ.get("SKIP_CLEANUP", "").lower() in ("1", "true", "yes"):
        logger.info(f"SKIP_CLEANUP set — keeping directory: {entity.directory_path}")
        return
    try:
        if entity.directory_path.exists():
            shutil.rmtree(entity.directory_path)
            logger.info(f"Cleaned up directory: {entity.directory_path}")
    except Exception as e:
        logger.error(f"Failed to cleanup directory: {e}")
