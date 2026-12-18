import os
import logging
import uuid
import tempfile
import shutil
import time
import zipfile
import requests
import hashlib
from typing import Callable, List, Dict, Optional, Tuple
from datetime import datetime
from app.core.config import settings
from app.schemas import (
    CallbackRequest,
    FolderZipItem,
    FolderZipResult,
    TaskStatus,
    ZipAndUploadRequest,
    ZipAndUploadResponse,
    ZipTaskResponse,
)
from app.services.blob_storage import storage_provider, BlobStorageError
from app.services.safe_paths import UnsafePathError, validate_key

logger = logging.getLogger(__name__)

HASH_CHUNK_BYTES = 1024 * 1024
# One object at a time is held while it is added; larger ones spill to disk.
SPOOL_MAX_BYTES = 8 * 1024 * 1024
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
# Unix mode bits in the high word, as make_archive wrote them.
ZIP_FILE_ATTRS = 0o100644 << 16
ZIP_DIR_ATTRS = (0o040755 << 16) | 0x10

# In-memory task store for zip tasks
_zip_tasks: Dict[str, dict] = {}


def should_exclude_subfolder(relative_path: str, excluded_folders: List[str]) -> bool:
    """Check if a subfolder should be excluded from the zip based on its relative path."""
    if not excluded_folders:
        return False

    # Normalize the relative path
    normalized_path = relative_path.replace("\\", "/").strip("/")

    for excluded in excluded_folders:
        normalized_excluded = excluded.replace("\\", "/").strip("/")

        # Check if the path starts with the excluded folder name
        if normalized_path == normalized_excluded or normalized_path.startswith(
            normalized_excluded + "/"
        ):
            return True

    return False


def create_zip_task(
    folders: List[FolderZipItem], callback: Optional[CallbackRequest] = None
) -> str:
    """Create a new zip task in memory."""
    task_id = str(uuid.uuid4())

    _zip_tasks[task_id] = {
        "task_id": task_id,
        "status": TaskStatus.PENDING,
        "folders": folders,
        "callback": callback,
        "total_folders": len(folders),
        "completed_folders": 0,
        "failed_folders": 0,
        "results": [],
        "error_message": None,
        "created_at": datetime.now(),
        "updated_at": datetime.now(),
    }

    return task_id


def get_zip_task(task_id: str) -> Optional[dict]:
    """Get zip task status by task ID."""
    return _zip_tasks.get(task_id)


def update_zip_task(task_id: str, **updates: object) -> None:
    """Update zip task status and related fields."""
    if task_id in _zip_tasks:
        for key, value in updates.items():
            _zip_tasks[task_id][key] = value
        _zip_tasks[task_id]["updated_at"] = datetime.now()


def compute_file_hash(file_path: str) -> str:
    """SHA-256 of a file, as lowercase hex (64 characters)."""
    hash_func = hashlib.sha256()

    with open(file_path, "rb") as file:
        while chunk := file.read(HASH_CHUNK_BYTES):
            hash_func.update(chunk)

    return hash_func.hexdigest()


def _zip_date_time(modified: datetime) -> tuple[int, int, int, int, int, int]:
    """Local date/time for a zip entry, as make_archive took it from the file mtime."""
    local = time.localtime(modified.timestamp())
    stamp = (
        local.tm_year,
        local.tm_mon,
        local.tm_mday,
        local.tm_hour,
        local.tm_min,
        local.tm_sec,
    )
    return max(stamp, ZIP_EPOCH)  # zip cannot store dates before 1980


def _write_zip_entries(
    zip_file: zipfile.ZipFile,
    objects: List[Tuple[str, int, datetime]],
    clean_prefix: str,
    is_excluded: Callable[[str], bool],
) -> Tuple[int, int, List[str], List[str]]:
    """Stream each object into the archive, one at a time.

    Only one object is held at a time, spooled to disk when large, so temporary
    disk use stays at about the size of the archive plus the largest object.
    Entry names are the keys relative to the prefix; a name that is not a plain
    relative path is skipped and returned in unsafe_keys, so the archive holds
    nothing that could unpack outside its folder.

    Returns (added_count, failed_count, unsafe_keys, excluded_paths). failed_count
    counts objects that could not be read from the store.
    """
    added = 0
    failed = 0
    unsafe_keys: List[str] = []
    excluded_paths: List[str] = []
    directories: set[str] = set()

    def add_directory(relative_dir: str, modified: datetime) -> None:
        if relative_dir in directories:
            return
        directories.add(relative_dir)
        info = zipfile.ZipInfo(relative_dir + "/", date_time=_zip_date_time(modified))
        info.external_attr = ZIP_DIR_ATTRS
        zip_file.writestr(info, b"")

    for key, size, modified in objects:
        relative_path = key[len(clean_prefix) :]
        if not relative_path:
            # The prefix's own folder marker is the archive root; counted, as
            # the earlier download-then-archive job counted it.
            added += 1
            continue
        if is_excluded(relative_path):
            excluded_paths.append(relative_path)
            continue
        try:
            validate_key(relative_path)
        except UnsafePathError as e:
            logger.warning(f"Skipped {key!r}: {e}")
            unsafe_keys.append(key)
            continue

        is_folder_marker = relative_path.endswith("/")
        parts = relative_path.rstrip("/").split("/")
        parent_count = len(parts) if is_folder_marker else len(parts) - 1
        for i in range(1, parent_count + 1):
            parent = "/".join(parts[:i])
            if not is_excluded(parent):
                add_directory(parent, modified)
        if is_folder_marker:
            added += 1
            continue

        try:
            with tempfile.SpooledTemporaryFile(max_size=SPOOL_MAX_BYTES) as buffer:
                storage_provider.download_fileobj(key, buffer)
                buffer.seek(0)
                info = zipfile.ZipInfo(
                    relative_path, date_time=_zip_date_time(modified)
                )
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = ZIP_FILE_ATTRS
                # The size lets zipfile write a zip64 entry for objects over 2 GiB
                info.file_size = size
                with zip_file.open(info, "w") as entry:
                    shutil.copyfileobj(buffer, entry, HASH_CHUNK_BYTES)
            added += 1
        except Exception as e:
            logger.warning(f"Failed to add {key!r} to the archive: {e}")
            failed += 1

    return added, failed, unsafe_keys, excluded_paths


def _require_free_space(folder: str, needed_bytes: int) -> None:
    """Fail before writing when the temp folder cannot hold the archive."""
    free = shutil.disk_usage(folder).free
    if needed_bytes + settings.zip_disk_headroom_bytes > free:
        raise BlobStorageError(
            f"Not enough temporary disk space for the archive: needs about "
            f"{needed_bytes} bytes plus {settings.zip_disk_headroom_bytes} headroom, "
            f"{free} free in {folder}"
        )


def process_single_folder_zip(folder_item: FolderZipItem) -> FolderZipResult:
    """Process zipping of a single folder, excluding specified subfolders."""

    temp_dir = None

    try:
        # Strip any s3://bucket/ prefix and refuse unsafe keys
        clean_s3_path = validate_key(folder_item.s3_path)
        clean_s3_zip_path = validate_key(folder_item.s3_zip_path)

        clean_prefix = (
            clean_s3_path if clean_s3_path.endswith("/") else clean_s3_path + "/"
        )

        # Create exclusion filter function
        def exclusion_filter(relative_path: str) -> bool:
            return should_exclude_subfolder(
                relative_path, folder_item.excluded_folders or []
            )

        objects = storage_provider.list_folder_objects(clean_prefix)
        included_sizes = [
            size
            for key, size, _modified in objects
            if not exclusion_filter(key[len(clean_prefix) :])
        ]
        included_bytes = sum(included_sizes)

        # The archive is written straight from the store, one object at a time,
        # so the temporary disk needs room for the archive and, while it is
        # added, the largest single object.
        temp_dir = tempfile.mkdtemp(prefix=f"zip_folder_{uuid.uuid4().hex[:8]}_")
        _require_free_space(temp_dir, included_bytes + max(included_sizes, default=0))
        temp_zip_path = os.path.join(temp_dir, "folder_content.zip")

        logger.info(
            f"Zipping {len(objects)} objects ({included_bytes} bytes) under "
            f"{clean_prefix} into {temp_zip_path}"
        )

        with zipfile.ZipFile(temp_zip_path, "w", zipfile.ZIP_DEFLATED) as zip_file:
            successful_count, failed_count, unsafe_keys, excluded_paths = (
                _write_zip_entries(zip_file, objects, clean_prefix, exclusion_filter)
            )
        if failed_count:
            # An incomplete archive must not replace the last good one or get a
            # new data_hash: fail, so the agency stays due and the next run
            # tries again.
            raise BlobStorageError(
                f"{failed_count} objects under {clean_prefix} could not be read; "
                "the archive was not uploaded"
            )
        skipped_note = None
        if unsafe_keys:
            # These keys fail on every run, so they are left out rather than
            # blocking the agency's archive for good; the result says so.
            skipped_note = (
                f"Left out {len(unsafe_keys)} objects whose names are not plain "
                f"relative paths: {unsafe_keys[:10]}"
            )
            logger.warning(skipped_note)

        # Extract unique excluded subfolders from excluded paths
        excluded_subfolders_found = []
        for excluded_path in excluded_paths:
            excluded_subfolder = (
                excluded_path.split("/")[0] if "/" in excluded_path else excluded_path
            )
            if excluded_subfolder not in excluded_subfolders_found:
                excluded_subfolders_found.append(excluded_subfolder)

        # If no files were downloaded, create an empty folder in the zip
        if successful_count == 0:
            logger.info(
                f"No files found in {clean_s3_path}, creating zip with empty folder"
            )

        logger.info(f"Created zip file {temp_zip_path} with {successful_count} entries")

        # Get zip file size
        zip_size = os.path.getsize(temp_zip_path)

        hashed = compute_file_hash(temp_zip_path)

        logger.info(f"Zip file created successfully. Size: {zip_size} bytes")

        # Upload zip file to S3
        blob_storage_path = storage_provider.upload_file(
            temp_zip_path, clean_s3_zip_path
        )

        logger.info(f"Zip file uploaded to {blob_storage_path}")

        return FolderZipResult(
            s3_path=folder_item.s3_path,
            s3_zip_path=folder_item.s3_zip_path,
            status="success",
            zip_size=zip_size,
            files_count=max(
                successful_count, 1
            ),  # At least 1 for the empty folder case
            excluded_subfolders=excluded_subfolders_found,
            data_hash=hashed,
            error_message=skipped_note,
        )

    except BlobStorageError as e:
        error_msg = f"Blob storage error: {str(e)}"
        return FolderZipResult(
            s3_path=folder_item.s3_path,
            s3_zip_path=folder_item.s3_zip_path,
            status="failed",
            error_message=error_msg,
            files_count=0,
            excluded_subfolders=[],
        )
    except Exception as e:
        error_msg = f"Unexpected error: {str(e)}"
        return FolderZipResult(
            s3_path=folder_item.s3_path,
            s3_zip_path=folder_item.s3_zip_path,
            status="failed",
            error_message=error_msg,
            files_count=0,
            excluded_subfolders=[],
        )
    finally:
        # Cleanup temporary directory
        if temp_dir and os.path.exists(temp_dir):
            try:
                shutil.rmtree(temp_dir)
                logger.info(f"Cleaned up temporary directory {temp_dir}")
            except Exception as e:
                logger.warning(
                    f"Failed to cleanup temporary directory {temp_dir}: {str(e)}"
                )


def process_zip_task(task_id: str) -> None:
    """Process a zip task by zipping all folders."""
    task_data = _zip_tasks.get(task_id)
    if not task_data:
        logger.error(f"Zip task {task_id} not found")
        return

    try:
        update_zip_task(task_id, status=TaskStatus.PROCESSING)

        results: list[dict] = []
        successful_zips = 0
        failed_zips = 0

        for folder_item in task_data["folders"]:
            try:
                result = process_single_folder_zip(folder_item)
                results.append(result.model_dump(mode="json"))

                if result.status == "success":
                    successful_zips += 1
                    logger.info(f"Successfully zipped folder {folder_item.s3_path}")
                else:
                    failed_zips += 1
                    logger.error(
                        f"Failed to zip folder {folder_item.s3_path}: {result.error_message}"
                    )

            except Exception as e:
                error_msg = (
                    f"Unexpected error processing {folder_item.s3_path}: {str(e)}"
                )
                results.append(
                    FolderZipResult(
                        s3_path=folder_item.s3_path,
                        s3_zip_path=folder_item.s3_zip_path,
                        status="failed",
                        error_message=error_msg,
                        files_count=0,
                        excluded_subfolders=[],
                    ).model_dump(mode="json")
                )
                failed_zips += 1
                logger.error(error_msg)

        # Update task with final results
        update_zip_task(
            task_id,
            status=TaskStatus.COMPLETED,
            completed_folders=successful_zips,
            failed_folders=failed_zips,
            results=results,
        )

        logger.info(
            f"Zip task {task_id} completed: {successful_zips} successful, {failed_zips} failed"
        )

        # Execute callback if provided
        callback = task_data.get("callback")
        if callback:
            execute_callback(task_id, callback, task_data, results)

    except Exception as e:
        error_msg = f"Zip task failed: {str(e)}"
        update_zip_task(task_id, status=TaskStatus.FAILED, error_message=error_msg)
        logger.error(f"Zip task {task_id} failed: {error_msg}")

        # Execute callback even on failure if provided
        callback = task_data.get("callback")
        if callback:
            execute_callback(task_id, callback, task_data, results=[])


def execute_callback(
    task_id: str,
    callback: CallbackRequest,
    task_data: dict,
    results: list[dict] | None = None,
) -> None:
    """Execute the callback HTTP request exactly as configured."""
    try:
        # Prepare headers
        headers = callback.headers or {}
        if "Content-Type" not in headers:
            headers["Content-Type"] = "application/json"

        # Get method and body from the CallbackRequest object
        method = callback.method.upper()
        body_data = callback.body or {}
        body_data["results"] = results

        # Make the callback request with only the configured data
        if method == "GET":
            response = requests.get(
                callback.url, headers=headers, params=body_data, timeout=30
            )
        else:  # POST, PUT, PATCH, etc.
            response = requests.request(
                method, callback.url, headers=headers, json=body_data, timeout=30
            )

        if response.status_code < 400:
            logger.info(
                f"Callback executed successfully for task {task_id}: {response.status_code}"
            )
        else:
            logger.warning(
                f"Callback returned error status for task {task_id}: {response.status_code} - {response.text}"
            )

    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to execute callback for task {task_id}: {str(e)}")
    except Exception as e:
        logger.error(
            f"Unexpected error executing callback for task {task_id}: {str(e)}"
        )


def zip_and_upload_folders_async(request: ZipAndUploadRequest) -> ZipTaskResponse:
    """Start background zipping and uploading of multiple folders."""
    if not request.folders:
        raise ValueError("No folders specified for zipping")

    # Create zip task with callback
    task_id = create_zip_task(request.folders, request.callback)

    return ZipTaskResponse(
        task_id=task_id,
        status=TaskStatus.PENDING,
        total_folders=len(request.folders),
        successful_zips=0,
        failed_zips=0,
        results=[],
    )


def zip_and_upload_folders(request: ZipAndUploadRequest) -> ZipAndUploadResponse:
    """Zip and upload multiple folders synchronously."""
    if not request.folders:
        raise ValueError("No folders specified for zipping")

    results: List[FolderZipResult] = []
    successful_zips = 0
    failed_zips = 0

    for folder_item in request.folders:
        try:
            result = process_single_folder_zip(folder_item)
            results.append(result)

            if result.status == "success":
                successful_zips += 1
                logger.info(f"Successfully zipped folder {folder_item.s3_path}")
            else:
                failed_zips += 1
                logger.error(
                    f"Failed to zip folder {folder_item.s3_path}: {result.error_message}"
                )

        except Exception as e:
            error_msg = f"Unexpected error processing {folder_item.s3_path}: {str(e)}"
            results.append(
                FolderZipResult(
                    s3_path=folder_item.s3_path,
                    s3_zip_path=folder_item.s3_zip_path,
                    status="failed",
                    error_message=error_msg,
                    files_count=0,
                    excluded_subfolders=[],
                )
            )
            failed_zips += 1
            logger.error(error_msg)

    return ZipAndUploadResponse(
        total_folders=len(request.folders),
        successful_zips=successful_zips,
        failed_zips=failed_zips,
        results=results,
    )
