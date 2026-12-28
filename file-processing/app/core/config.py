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
    # The shared volume the scrapper and cleaning services write to (their
    # SCRAPED_DIRECTORY). Local paths are accepted only under this folder or
    # source_path.
    scraped_directory: Path = Path("/scrapped-data")
    aws_access_key_id: str
    aws_secret_access_key: str
    aws_region: str = "us-east-1"
    s3_bucket_name: str
    s3_endpoint_url: str
    s3_presigned_url_expiration: int = 3600
    # Where app.log is written, and how large it may grow before it rotates.
    log_file_path: Path = Path("app.log")
    log_max_bytes: int = 10 * 1024 * 1024
    log_backup_count: int = 5
    # Largest object a presigned upload URL is issued for. Matches the GUI's
    # 30 MiB limit; the size is signed into the URL, so the store enforces it.
    max_upload_bytes: int = 30 * 1024 * 1024
    # Free space kept on the temporary disk on top of the archive being built.
    zip_disk_headroom_bytes: int = 64 * 1024 * 1024
    # FastAPI's /docs, /redoc and /openapi.json. Off unless asked for: they list
    # every endpoint and are not needed in production.
    enable_api_docs: bool = False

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

    @property
    def allowed_local_roots(self) -> list[Path]:
        """Folders a local path may point into; the first one resolves relative paths."""
        return [self.source_path, self.scraped_directory]


settings = Settings()  # type: ignore[call-arg]
