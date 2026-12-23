from pathlib import Path

from pydantic import DirectoryPath, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_SERVICE_DIR = Path(__file__).resolve().parent.parent

# Service endpoints live in the shared constants.ini, not in code.
# Docker mounts it at /app/constants.ini; locally it is read from the repo root.
CONSTANTS_FILES = (
    _SERVICE_DIR.parent / "constants.ini",
    _SERVICE_DIR / "constants.ini",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=CONSTANTS_FILES, extra="ignore")

    ckb_ruuter_internal: str
    export_path: DirectoryPath = Path("/exported-data")
    export_page_size: int = 1000
    ckb_request_timeout: int = 35
    # Sent to Ruuter-internal in the x-ruuter-service-key header. Comes from
    # the deployment (constants.ini or the environment), never from the repo.
    data_export_service_key: SecretStr = SecretStr("")
    # Key of whoever runs exports (an operator or a job outside this repo),
    # checked on every request (app/service_keys.py). Same source; unset lets
    # no one in.
    ops_service_key: SecretStr = SecretStr("")


settings = Settings()  # type: ignore[call-arg]
