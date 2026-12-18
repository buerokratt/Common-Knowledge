"""The key check every endpoint except /health runs first.

A caller sends its key in the x-ruuter-service-key header. A request passes
only if the header holds the key of Ruuter-internal, the only service that
calls this one. /health stays open: the probes use it.

The key is read from the Settings the lifespan put on app.state, as every
handler reads its settings.
"""

import hmac
from collections.abc import Iterable
from typing import Annotated

from fastapi import Header, HTTPException, Request, status
from pydantic import SecretStr

from exporter.api.config import Settings
from exporter.services.ckb_ruuter import SERVICE_KEY_HEADER


def is_allowed_key(sent: str | None, allowed: Iterable[SecretStr]) -> bool:
    """Whether `sent` is one of the `allowed` keys.

    A missing or empty header never matches, and neither does the literal
    "[#...]" text a Ruuter sends when its constants.ini does not define the
    key. An allowed key that is not set is skipped, so it lets no one in.
    """
    if not sent or sent.startswith("[#"):
        return False
    sent_bytes = sent.encode()
    return any(
        hmac.compare_digest(sent_bytes, value.encode())
        for value in (key.get_secret_value() for key in allowed)
        if value
    )


def require_service_key(
    request: Request,
    x_ruuter_service_key: Annotated[
        str | None, Header(alias=SERVICE_KEY_HEADER)
    ] = None,
) -> None:
    """Reject the request with 401 unless it carries an allowed caller's key."""
    settings: Settings = request.app.state.settings
    if not is_allowed_key(
        x_ruuter_service_key, (settings.ckb_ruuter_internal_service_key,)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="unauthorized"
        )
