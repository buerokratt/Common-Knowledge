from pathlib import Path

from pydantic import DirectoryPath
from pydantic_settings import BaseSettings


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

    class Config:
        env_file = ".env"

    @property
    def allowed_local_roots(self) -> list[Path]:
        """Folders a local path may point into; the first one resolves relative paths."""
        return [self.source_path, self.scraped_directory]


settings = Settings()  # type: ignore[call-arg]
