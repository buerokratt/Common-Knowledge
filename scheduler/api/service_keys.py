"""The key check every endpoint of this service runs first.

A caller sends its key in the x-ruuter-service-key header. A request passes
only if the header holds the key of a service allowed to call this one:
Ruuter-internal.

The key comes from the shared constants.ini, as for the other services, or
from the environment, which overrides it. It is read with the standard library
because this service does not depend on pydantic-settings.
"""

import hmac
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated

from fastapi import Header, HTTPException, status
from pydantic import SecretStr

SERVICE_KEY_HEADER = "x-ruuter-service-key"

_SERVICE_DIR = Path(__file__).resolve().parent.parent

# Docker mounts constants.ini at /app/constants.ini; locally it is read from
# the repository root. A later file overrides an earlier one.
CONSTANTS_FILES = (
    _SERVICE_DIR.parent / "constants.ini",
    _SERVICE_DIR / "constants.ini",
)


def _read_constants(files: Iterable[Path]) -> dict[str, str]:
    """NAME=value lines from the files that exist; blank and # lines skipped."""
    values: dict[str, str] = {}
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, _, value = line.partition("=")
            values[name.strip().upper()] = value.strip().strip("\"'")
    return values


def _read_key(name: str, constants: dict[str, str]) -> SecretStr:
    return SecretStr(os.environ.get(name, constants.get(name, "")))


_CONSTANTS = _read_constants(CONSTANTS_FILES)
# Unset lets no one in. Never logged.
_ALLOWED = (_read_key("CKB_RUUTER_INTERNAL_SERVICE_KEY", _CONSTANTS),)
del _CONSTANTS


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
    if not is_allowed_key(x_ruuter_service_key, _ALLOWED):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="unauthorized"
        )
