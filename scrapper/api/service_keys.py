"""The key check every endpoint of this service runs first.

A caller sends its key in the x-ruuter-service-key header. A request passes
only if the header holds the key of a service allowed to call this one: the
user-facing Ruuter or Ruuter-internal.

The keys are read here rather than in scrapper/settings.py, for the reason
scrapper/ruuter_internal.py gives.
"""

import hmac
from collections.abc import Iterable
from typing import Annotated

from fastapi import Header, HTTPException, status
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from scrapper.settings import CONSTANTS_FILES

SERVICE_KEY_HEADER = "x-ruuter-service-key"


class _AllowedKeys(BaseSettings):
    model_config = SettingsConfigDict(env_file=CONSTANTS_FILES, extra="ignore")

    # Keys of the services allowed to call this one. Come from the deployment
    # (constants.ini or the environment), never from the repo. An unset key
    # lets no one in.
    ckb_ruuter_service_key: SecretStr = SecretStr("")
    ckb_ruuter_internal_service_key: SecretStr = SecretStr("")


_ALLOWED = _AllowedKeys()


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
    x_ruuter_service_key: Annotated[
        str | None, Header(alias=SERVICE_KEY_HEADER)
    ] = None,
) -> None:
    """Reject the request with 401 unless it carries an allowed caller's key."""
    allowed = (
        _ALLOWED.ckb_ruuter_service_key,
        _ALLOWED.ckb_ruuter_internal_service_key,
    )
    if not is_allowed_key(x_ruuter_service_key, allowed):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="unauthorized"
        )
