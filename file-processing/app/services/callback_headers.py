"""Headers for the callback a task makes when it ends."""

from typing import Dict, Optional

from app.core.config import settings
from app.core.service_keys import SERVICE_KEY_HEADER


def _is_ruuter_internal(url: str) -> bool:
    base = settings.ckb_ruuter_internal.rstrip("/")
    return bool(base) and (url == base or url.startswith(base + "/"))


def callback_headers(url: str, headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    """The headers to send with a callback to `url`.

    A copy of the caller's headers, with a JSON content type by default. A
    callback to Ruuter-internal also gets this service's key. Any other URL
    never does, since the caller chooses the URL.
    """
    result = dict(headers or {})
    result.setdefault("Content-Type", "application/json")
    key = settings.file_processing_service_key.get_secret_value()
    if key and _is_ruuter_internal(url):
        result[SERVICE_KEY_HEADER] = key
    return result
