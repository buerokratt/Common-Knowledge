import asyncio
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler

from fastapi import Depends, FastAPI

from app.api import api_router
from app.core.service_keys import require_service_key
from app.core.config import settings
from app.services import upload_service

logger = logging.getLogger(__name__)


async def cleanup_background_task() -> None:
    """Background task to periodically clean up old tasks."""
    while True:
        try:
            # Clean up tasks older than 24 hours every hour
            await asyncio.sleep(3600)  # 1 hour
            upload_service.cleanup_old_tasks(max_age_hours=24)
        except Exception as e:
            logger.error(f"Error in cleanup task: {str(e)}")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Rotate app.log so it cannot fill the disk.
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s - %(asctime)s - %(name)s - %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            RotatingFileHandler(
                settings.log_file_path,
                maxBytes=settings.log_max_bytes,
                backupCount=settings.log_backup_count,
            ),
        ],
    )

    # Startup
    logger.info("Starting File Processing API")

    # Start cleanup task (optional)
    cleanup_task = asyncio.create_task(cleanup_background_task())

    yield

    # Shutdown
    cleanup_task.cancel()
    try:
        await cleanup_task
    except asyncio.CancelledError:
        pass

    logger.info("File Processing API shutdown complete")


# /docs, /redoc and /openapi.json only when ENABLE_API_DOCS is set.
_docs_enabled = settings.enable_api_docs
app = FastAPI(
    title="File Processing API",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)

# Every /api/v1 endpoint checks the caller's key first
# (app/core/service_keys.py). /docs stays open for the liveness probe.
app.include_router(
    api_router, prefix="/api/v1", dependencies=[Depends(require_service_key)]
)


@app.get("/health")
def health() -> dict:
    """Liveness probe. It replaces /docs, which is off by default."""
    return {"status": "ok"}
