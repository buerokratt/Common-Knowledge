from pathlib import Path

from pydantic import DirectoryPath, SecretStr
from pydantic_settings import BaseSettings

_CONFIG_PATH = Path(__file__).resolve()

# CKB_RUUTER_INTERNAL and this service's key come from the shared
# constants.ini, as for the other services. Compose and the chart mount it at
# /app/constants.ini (parents[2] in the container); a local run reads the
# repository root's (parents[3]). An environment variable overrides both.
CONSTANTS_FILES = (
    _CONFIG_PATH.parents[3] / "constants.ini",
    _CONFIG_PATH.parents[2] / "constants.ini",
)


class Settings(BaseSettings):
    source_path: DirectoryPath = Path("/source")
    aws_access_key_id: str
    aws_secret_access_key: str
    aws_region: str = "us-east-1"
    s3_bucket_name: str
    s3_endpoint_url: str
    s3_presigned_url_expiration: int = 3600

    # Callbacks to Ruuter-internal carry this service's key in the
    # x-ruuter-service-key header. Callbacks to any other URL never do.
    ckb_ruuter_internal: str = ""
    file_processing_service_key: SecretStr = SecretStr("")
    # Keys of the services allowed to call this one, checked on every
    # /api/v1 request (app/core/service_keys.py). Unset lets no one in.
    ckb_ruuter_service_key: SecretStr = SecretStr("")
    ckb_ruuter_internal_service_key: SecretStr = SecretStr("")

    class Config:
        env_file = (".env", *CONSTANTS_FILES)
        extra = "ignore"


settings = Settings()  # type: ignore[call-arg]
