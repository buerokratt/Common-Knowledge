import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Callable, List, Optional, Tuple

import boto3
import botocore.session
from botocore.config import Config
from botocore.exceptions import ClientError, NoCredentialsError

from app.core.config import settings
from app.core.constants import S3_URI_SCHEME
from app.services.blob_storage import BlobStorageProvider, BlobStorageError
from app.services.safe_paths import UnsafePathError, safe_join, validate_key

logger = logging.getLogger(__name__)

session = botocore.session.get_session()
session.set_config_variable("s3", {"signature_version": "s3v4"})


def _inside_target(target_dir: str, relative: str) -> Path:
    """Local path for ``relative`` under ``target_dir``, checked before it is written.

    ``safe_join`` refuses unsafe segments and resolves symlinks; the result is
    checked again here with ``is_relative_to`` so every write site states it.
    """
    target_root = Path(target_dir).resolve()
    candidate = safe_join(target_root, relative)
    if not candidate.is_relative_to(target_root) or candidate == target_root:
        raise UnsafePathError(f"Path leaves its folder: {relative!r}")
    return candidate


class S3Provider(BlobStorageProvider):
    def __init__(self) -> None:
        self.s3_client = boto3.client(
            "s3",
            aws_access_key_id=settings.aws_access_key_id,
            aws_secret_access_key=settings.aws_secret_access_key,
            region_name=settings.aws_region,
            endpoint_url=settings.s3_endpoint_url,
            # Path-style, as content-external does: S3-compatible stores such as
            # SeaweedFS serve virtual-host-style requests only with a configured domain.
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )
        self.bucket_name = settings.s3_bucket_name

    def upload_file_content(
        self,
        file_content: bytes,
        destination_path: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Upload file content directly to S3.

        Args:
            file_content: Raw file content as bytes
            destination_path: S3 destination path
            content_type: MIME type of the file

        Returns:
            str: S3 URI of uploaded file
        """
        try:
            key = validate_key(destination_path)
            self.s3_client.put_object(
                Bucket=self.bucket_name,
                Key=key,
                Body=file_content,
                ContentType=content_type,
            )
            return f"{S3_URI_SCHEME}{self.bucket_name}/{key}"
        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except ClientError as e:
            raise BlobStorageError(f"S3 upload failed: {str(e)}") from e
        except Exception as e:
            raise BlobStorageError(f"Upload failed: {str(e)}") from e

    def upload_file(self, source_file_path: str, destination_path: str) -> str:
        try:
            if not os.path.exists(source_file_path):
                raise BlobStorageError(f"Source file not found: {source_file_path}")

            key = validate_key(destination_path)
            self.s3_client.upload_file(source_file_path, self.bucket_name, key)
            return f"{S3_URI_SCHEME}{self.bucket_name}/{key}"
        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except ClientError as e:
            raise BlobStorageError(f"S3 upload failed: {str(e)}") from e
        except Exception as e:
            raise BlobStorageError(f"Upload failed: {str(e)}") from e

    def generate_download_url(self, path: str) -> tuple[str, datetime]:
        try:
            key = validate_key(path)
            if not self.file_exists(key):
                raise BlobStorageError(f"File not found in blob storage: {path}")

            url = self.s3_client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket_name, "Key": key},
                ExpiresIn=settings.s3_presigned_url_expiration,
            )
            expires_at = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(
                seconds=settings.s3_presigned_url_expiration
            )

            return url, expires_at
        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except ClientError as e:
            raise BlobStorageError(f"Failed to generate download URL: {str(e)}") from e
        except Exception as e:
            raise BlobStorageError(f"Failed to generate download URL: {str(e)}") from e

    def file_exists(self, path: str) -> bool:
        try:
            self.s3_client.head_object(Bucket=self.bucket_name, Key=path)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "404":
                return False
            raise BlobStorageError(f"Error checking file existence: {str(e)}") from e
        except Exception as e:
            raise BlobStorageError(f"Error checking file existence: {str(e)}") from e

    def download_file(self, blob_path: str, local_file_path: str) -> bool:
        """Download a file from S3 to local filesystem."""
        s3_key = blob_path
        try:
            s3_key = validate_key(blob_path)
            # Ensure the local directory exists
            os.makedirs(os.path.dirname(local_file_path), exist_ok=True)

            # Download the file
            self.s3_client.download_file(self.bucket_name, s3_key, local_file_path)

            return os.path.exists(local_file_path)

        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except ClientError as e:
            error_code = e.response["Error"]["Code"]
            if error_code == "NoSuchKey":
                raise BlobStorageError(f"File not found in S3: {s3_key}") from e
            else:
                raise BlobStorageError(f"S3 download failed: {str(e)}") from e
        except Exception as e:
            raise BlobStorageError(f"Download failed: {str(e)}") from e

    def list_folder_files(self, s3_prefix: str) -> List[Tuple[str, int]]:
        """List all files in an S3 folder/prefix.

        Args:
            s3_prefix: S3 prefix/folder path

        Returns:
            List of tuples containing (file_key, file_size)
        """
        try:
            files = []
            paginator = self.s3_client.get_paginator("list_objects_v2")

            # Ensure prefix ends with / for proper folder listing
            if s3_prefix and not s3_prefix.endswith("/"):
                s3_prefix += "/"

            page_iterator = paginator.paginate(
                Bucket=self.bucket_name, Prefix=s3_prefix
            )

            for page in page_iterator:
                if "Contents" in page:
                    files.extend(
                        (obj["Key"], obj["Size"])
                        for obj in page["Contents"]
                        if not obj["Key"].endswith("/")
                    )

            return files

        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except ClientError as e:
            raise BlobStorageError(f"Failed to list folder contents: {str(e)}") from e
        except Exception as e:
            raise BlobStorageError(f"Failed to list folder contents: {str(e)}") from e

    def list_folder_objects(self, s3_prefix: str) -> List[Tuple[str, int, datetime]]:
        """List every object under a folder prefix, folder markers included.

        Returns (key, size, last_modified) tuples. An empty or unsafe prefix is
        refused: it would list the whole bucket.
        """
        try:
            clean_prefix = validate_key(s3_prefix)
            if not clean_prefix.endswith("/"):
                clean_prefix += "/"
            paginator = self.s3_client.get_paginator("list_objects_v2")
            objects: List[Tuple[str, int, datetime]] = []
            for page in paginator.paginate(
                Bucket=self.bucket_name, Prefix=clean_prefix
            ):
                objects.extend(
                    (obj["Key"], obj["Size"], obj["LastModified"])
                    for obj in page.get("Contents", [])
                )
            return objects
        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except Exception as e:
            raise BlobStorageError(f"Failed to list folder contents: {str(e)}") from e

    def download_fileobj(self, blob_path: str, fileobj: IO[bytes]) -> None:
        """Stream one object into an open binary file object."""
        try:
            key = validate_key(blob_path)
            self.s3_client.download_fileobj(self.bucket_name, key, fileobj)
        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except Exception as e:
            raise BlobStorageError(f"Download failed: {str(e)}") from e

    def download_folder(
        self,
        s3_prefix: str,
        local_folder_path: str,
        exclusion_filter: Optional[Callable[[str], bool]] = None,
    ) -> Tuple[int, int, List[Tuple[str, str, bool, Optional[str]]], List[str]]:
        """Download all files from an S3 folder to local filesystem with optional exclusion filter.

        Args:
            s3_prefix: S3 prefix/folder path
            local_folder_path: Local folder where files should be saved
            exclusion_filter: Optional function that takes relative path and returns True if file should be excluded

        Returns:
            Tuple of (successful_count, failed_count, results, excluded_paths)
            Results is list of (s3_key, local_path, success, error_message)
            Excluded_paths is list of relative paths that were excluded
        """
        try:
            # Ensure prefix ends with / for proper folder listing. An empty or
            # unsafe prefix is refused: it would copy the whole bucket.
            clean_prefix = validate_key(s3_prefix)
            if not clean_prefix.endswith("/"):
                clean_prefix += "/"

            # List all objects (files AND folder markers) in the folder
            all_objects = []
            paginator = self.s3_client.get_paginator("list_objects_v2")

            page_iterator = paginator.paginate(
                Bucket=self.bucket_name, Prefix=clean_prefix
            )

            for page in page_iterator:
                if "Contents" in page:
                    all_objects.extend(
                        (obj["Key"], obj["Size"], obj["LastModified"])
                        for obj in page["Contents"]
                    )

            if not all_objects:
                return 0, 0, [], []

            successful_downloads = 0
            failed_downloads = 0
            results = []
            excluded_paths = []

            # Keep track of all parent directories that should exist
            # even if their contents are excluded
            parent_dirs_to_create = set()

            # First pass: collect all parent directories from files
            for s3_key, _file_size, _last_modified in all_objects:
                relative_path = s3_key[len(clean_prefix) :] if clean_prefix else s3_key

                # Add parent directories to the set (for files only, not folder markers)
                if not s3_key.endswith("/"):
                    path_parts = relative_path.split("/")
                    for i in range(len(path_parts) - 1):  # Exclude filename
                        parent_dir = "/".join(path_parts[: i + 1])
                        if parent_dir:
                            parent_dirs_to_create.add(parent_dir)

            # Second pass: process all objects
            for s3_key, _file_size, last_modified in all_objects:
                # Calculate relative path by removing the prefix
                relative_path = s3_key[len(clean_prefix) :] if clean_prefix else s3_key
                try:
                    # Check if this object should be excluded
                    if exclusion_filter and exclusion_filter(relative_path):
                        excluded_paths.append(relative_path)
                        continue

                    # Handle folder markers (empty folders)
                    if s3_key.endswith("/"):
                        # This is an empty folder marker
                        folder_rel_path = relative_path.rstrip("/")
                        # The prefix's own marker names the target folder itself;
                        # every other marker must stay inside it.
                        local_folder_full = (
                            str(_inside_target(local_folder_path, folder_rel_path))
                            if folder_rel_path
                            else local_folder_path
                        )

                        # Create the empty folder
                        os.makedirs(local_folder_full, exist_ok=True)

                        # Set the folder's modification time to match S3
                        if os.path.exists(local_folder_full):
                            timestamp = last_modified.timestamp()
                            os.utime(local_folder_full, (timestamp, timestamp))
                            results.append((s3_key, local_folder_full, True, None))
                            successful_downloads += 1
                        else:
                            results.append(
                                (s3_key, local_folder_full, False, "Folder not created")
                            )
                            failed_downloads += 1
                    else:
                        # This is a regular file. The key comes from the bucket
                        # listing, so keep the result inside the target folder:
                        # a key with '..' or an empty segment is refused and
                        # reported as failed, nothing is written.
                        local_file_path = str(
                            _inside_target(local_folder_path, relative_path)
                        )

                        # Ensure local directory exists
                        os.makedirs(os.path.dirname(local_file_path), exist_ok=True)

                        # Download the file
                        self.s3_client.download_file(
                            self.bucket_name, s3_key, local_file_path
                        )

                        # Set the file's modification time to match S3
                        if os.path.exists(local_file_path):
                            # Convert datetime to timestamp
                            timestamp = last_modified.timestamp()
                            os.utime(local_file_path, (timestamp, timestamp))

                            results.append((s3_key, local_file_path, True, None))
                            successful_downloads += 1
                        else:
                            results.append(
                                (
                                    s3_key,
                                    local_file_path,
                                    False,
                                    "File not found after download",
                                )
                            )
                            failed_downloads += 1

                except Exception as e:
                    error_msg = f"Failed to process {s3_key}: {str(e)}"
                    # Only a label for the report; nothing is written to it.
                    local_path = f"{local_folder_path}/{relative_path}"
                    results.append((s3_key, local_path, False, error_msg))
                    failed_downloads += 1

            # Third pass: create any parent directories that became empty due to exclusions
            for parent_dir in parent_dirs_to_create:
                if not (exclusion_filter and exclusion_filter(parent_dir)):
                    try:
                        local_parent_path = _inside_target(
                            local_folder_path, parent_dir
                        )
                        if not local_parent_path.exists():
                            local_parent_path.mkdir(parents=True, exist_ok=True)
                            # Don't count these in successful_downloads as they're implicit
                    except UnsafePathError:
                        logger.warning(
                            f"Skipped folder outside the target folder: {parent_dir!r}"
                        )
                    except Exception:
                        # Log but don't fail for directory creation issues
                        pass

            return successful_downloads, failed_downloads, results, excluded_paths

        except Exception as e:
            raise BlobStorageError(f"Failed to download folder: {str(e)}") from e

    def clean_path(self, path: str) -> str:
        """Return the bare key of ``path`` (``s3://bucket/`` stripped).

        Raises UnsafePathError (a ValueError) for a key with '..', an empty
        segment, a leading '/', a backslash or a control character.
        """
        return validate_key(path)

    def generate_upload_urls(
        self,
        paths: List[str],
        content_type: Optional[str] = None,
        expires_in: Optional[int] = None,
        content_length: Optional[int] = None,
    ) -> List[tuple[str, str, datetime]]:
        """Generate presigned upload URLs for multiple blob paths.

        Args:
            paths: List of blob paths to generate upload URLs for
            content_type: Optional content type for the upload
            expires_in: Optional expiration time in seconds
            content_length: Optional exact size in bytes. It is signed into the
                URL (``content-length`` is a signed header), so the store
                refuses an upload of any other size.

        Returns:
            List of tuples containing (path, upload_url, expires_at)
        """
        try:
            expiration_seconds = expires_in or settings.s3_presigned_url_expiration
            expires_at = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(
                seconds=expiration_seconds
            )

            upload_urls = []

            for path in paths:
                # Clean the blob_path - remove any s3:// prefix if present
                clean_path = self.clean_path(path)

                params: dict[str, str | int] = {
                    "Bucket": self.bucket_name,
                    "Key": clean_path,
                }

                # Add content type if provided
                if content_type:
                    params["ContentType"] = content_type

                # Sign the exact size, so a larger body is refused by the store
                if content_length is not None:
                    params["ContentLength"] = content_length

                url = self.s3_client.generate_presigned_url(
                    "put_object", Params=params, ExpiresIn=expiration_seconds
                )

                upload_urls.append((path, url, expires_at))

            return upload_urls

        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except ClientError as e:
            raise BlobStorageError(f"Failed to generate upload URLs: {str(e)}") from e
        except Exception as e:
            raise BlobStorageError(f"Failed to generate upload URLs: {str(e)}") from e

    def move_file(self, source_path: str, destination_path: str) -> bool:
        """Move a file from source to destination within S3.

        Args:
            source_path: Source file path in S3
            destination_path: Destination file path in S3

        Returns:
            bool: True if move was successful, False otherwise
        """
        try:
            source_path = validate_key(source_path)
            destination_path = validate_key(destination_path)

            # S3 has no rename: a move is a copy, a check, then a delete. The
            # source is deleted only once the copy is confirmed complete, so an
            # interrupted move leaves the source in place (and, at worst, a copy).
            source_size = self._object_size(source_path)
            if source_size is None:
                raise BlobStorageError(f"Source file not found: {source_path}")

            # Copy the object to the new location
            copy_source = {"Bucket": self.bucket_name, "Key": source_path}

            self.s3_client.copy_object(
                CopySource=copy_source, Bucket=self.bucket_name, Key=destination_path
            )

            # Verify the copy is complete before the source is removed
            destination_size = self._object_size(destination_path)
            if destination_size != source_size:
                self._delete_quietly(destination_path)
                raise BlobStorageError(
                    f"File copy verification failed: {destination_path} has "
                    f"{destination_size} bytes, the source {source_size}"
                )

            # Delete the source file
            self.s3_client.delete_object(Bucket=self.bucket_name, Key=source_path)

            # Verify the source file was deleted
            if self.file_exists(source_path):
                # Attempt to clean up the destination if source deletion failed
                self._delete_quietly(destination_path)
                raise BlobStorageError("Source file deletion failed")

            return True

        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except ClientError as e:
            raise BlobStorageError(f"S3 move operation failed: {str(e)}") from e
        except BlobStorageError:
            raise  # Re-raise blob storage exceptions
        except Exception as e:
            raise BlobStorageError(f"Move operation failed: {str(e)}") from e

    def move_folder(self, source_prefix: str, destination_prefix: str) -> bool:
        """Move a folder from source to destination within S3.

        Args:
            source_prefix: Source folder prefix in S3 (should end with /)
            destination_prefix: Destination folder prefix in S3 (should end with /)

        Returns:
            bool: True if move was successful, False otherwise
        """
        try:
            # An empty or unsafe prefix would move the whole bucket
            source_prefix = validate_key(source_prefix)
            destination_prefix = validate_key(destination_prefix)

            # List all objects in the source folder
            all_objects = []
            paginator = self.s3_client.get_paginator("list_objects_v2")

            page_iterator = paginator.paginate(
                Bucket=self.bucket_name, Prefix=source_prefix
            )

            for page in page_iterator:
                if "Contents" in page:
                    all_objects.extend(
                        (obj["Key"], obj["Size"]) for obj in page["Contents"]
                    )

            if not all_objects:
                # Empty folder or doesn't exist - create destination folder marker if needed
                if not destination_prefix.endswith("/"):
                    destination_prefix += "/"

                # Create empty folder marker at destination
                self.s3_client.put_object(
                    Bucket=self.bucket_name, Key=destination_prefix, Body=b""
                )
                return True

            # Phase 1: copy every object and confirm each copy is complete
            # (same size). A failure here removes the copies made so far; every
            # source is still in place.
            copied_objects: List[Tuple[str, str]] = []
            try:
                for source_key, source_size in all_objects:
                    relative_path = source_key[len(source_prefix) :]
                    destination_key = destination_prefix + relative_path

                    copy_source = {"Bucket": self.bucket_name, "Key": source_key}
                    self.s3_client.copy_object(
                        CopySource=copy_source,
                        Bucket=self.bucket_name,
                        Key=destination_key,
                    )

                    destination_size = self._object_size(destination_key)
                    if destination_size != source_size:
                        self._delete_quietly(destination_key)
                        raise BlobStorageError(
                            f"Copy verification failed for {source_key}: "
                            f"{destination_size} bytes, the source {source_size}"
                        )

                    copied_objects.append((source_key, destination_key))
            except Exception as e:
                logger.error(f"Folder move failed while copying, removing copies: {e}")
                for _, destination_key in copied_objects:
                    self._delete_quietly(destination_key)
                raise BlobStorageError(f"Folder move failed: {str(e)}") from e

            # Phase 2: delete the sources. Every object now exists at the
            # destination, so nothing is rolled back from here on: undoing the
            # copies would lose any object whose source is already deleted. If a
            # delete fails, the error is raised and a retry lists what is left
            # under the source prefix and finishes the move.
            for source_key, _ in copied_objects:
                self.s3_client.delete_object(Bucket=self.bucket_name, Key=source_key)

            # Clean up empty folder markers in the source path
            self._cleanup_empty_folders(source_prefix)

            return True

        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except ClientError as e:
            raise BlobStorageError(f"S3 folder move operation failed: {str(e)}") from e
        except BlobStorageError:
            raise  # Re-raise blob storage exceptions
        except Exception as e:
            raise BlobStorageError(f"Folder move operation failed: {str(e)}") from e

    def delete_file(self, path: str) -> bool:
        """Delete a file from S3.

        Args:
            path: File path in S3 to delete

        Returns:
            bool: True if deletion was successful, False otherwise
        """
        try:
            path = validate_key(path)

            # Check if file exists before attempting deletion
            if not self.file_exists(path):
                raise BlobStorageError(f"File not found: {path}")

            # Delete the file
            self.s3_client.delete_object(Bucket=self.bucket_name, Key=path)

            # Verify the file was deleted
            if self.file_exists(path):
                raise BlobStorageError("File deletion verification failed")

            return True

        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except ClientError as e:
            raise BlobStorageError(f"S3 delete operation failed: {str(e)}") from e
        except BlobStorageError:
            raise  # Re-raise blob storage exceptions
        except Exception as e:
            raise BlobStorageError(f"Delete operation failed: {str(e)}") from e

    def delete_folder(self, prefix: str) -> bool:
        """Delete a folder and all its contents from S3.

        Args:
            prefix: Folder prefix in S3 (should end with /)

        Returns:
            bool: True if deletion was successful, False otherwise
        """
        try:
            # An empty or unsafe prefix would delete the whole bucket
            prefix = validate_key(prefix)

            # Ensure prefix ends with / for proper folder handling
            if not prefix.endswith("/"):
                prefix += "/"

            # List all objects in the folder
            all_objects = []
            paginator = self.s3_client.get_paginator("list_objects_v2")

            page_iterator = paginator.paginate(Bucket=self.bucket_name, Prefix=prefix)

            for page in page_iterator:
                if "Contents" in page:
                    all_objects.extend({"Key": obj["Key"]} for obj in page["Contents"])

            if not all_objects:
                # No objects found - folder doesn't exist or is already empty
                logger.info(f"No objects found for prefix {prefix}")
                return True

            # Delete objects in batches (S3 allows up to 1000 objects per batch)
            batch_size = 1000
            deleted_count = 0

            for i in range(0, len(all_objects), batch_size):
                batch = all_objects[i : i + batch_size]

                response = self.s3_client.delete_objects(
                    Bucket=self.bucket_name,
                    Delete={
                        "Objects": batch,
                        "Quiet": False,  # Return info about deleted objects
                    },
                )

                # Check for any errors in the batch deletion
                if "Errors" in response and response["Errors"]:
                    error_messages = [
                        f"Key: {error['Key']}, Code: {error['Code']}, Message: {error['Message']}"
                        for error in response["Errors"]
                    ]
                    raise BlobStorageError(
                        f"Batch delete errors: {'; '.join(error_messages)}"
                    )

                # Count successfully deleted objects
                if "Deleted" in response:
                    deleted_count += len(response["Deleted"])

            logger.info(
                f"Successfully deleted {deleted_count} objects from folder {prefix}"
            )

            # Verify deletion by checking if any objects still exist with this prefix
            verify_response = self.s3_client.list_objects_v2(
                Bucket=self.bucket_name, Prefix=prefix, MaxKeys=1
            )

            if "Contents" in verify_response and len(verify_response["Contents"]) > 0:
                remaining_objects = [obj["Key"] for obj in verify_response["Contents"]]
                raise BlobStorageError(
                    f"Deletion verification failed. Remaining objects: {remaining_objects}"
                )

            return True

        except NoCredentialsError:
            raise BlobStorageError("AWS credentials not found") from None
        except ClientError as e:
            raise BlobStorageError(
                f"S3 folder delete operation failed: {str(e)}"
            ) from e
        except BlobStorageError:
            raise  # Re-raise blob storage exceptions
        except Exception as e:
            raise BlobStorageError(f"Folder delete operation failed: {str(e)}") from e

    def _object_size(self, key: str) -> Optional[int]:
        """Size in bytes of an object, or None when it does not exist."""
        try:
            response = self.s3_client.head_object(Bucket=self.bucket_name, Key=key)
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        return int(response["ContentLength"])

    def _delete_quietly(self, key: str) -> None:
        """Best-effort delete used to undo a copy; a failure is only logged."""
        try:
            self.s3_client.delete_object(Bucket=self.bucket_name, Key=key)
        except Exception as e:
            logger.warning(f"Could not remove {key} after a failed move: {e}")

    def _cleanup_empty_folders(self, folder_prefix: str) -> None:
        """Clean up empty folder markers after moving folder contents.

        Args:
            folder_prefix: The folder prefix that was moved from
        """
        try:
            # Remove trailing slash for processing
            clean_prefix = folder_prefix.rstrip("/")

            # Work backwards through the path hierarchy
            path_parts = clean_prefix.split("/")

            for i in range(len(path_parts), 0, -1):
                current_path = "/".join(path_parts[:i])
                folder_marker = current_path + "/"

                # Check if this folder marker exists
                try:
                    self.s3_client.head_object(
                        Bucket=self.bucket_name, Key=folder_marker
                    )

                    # Check if the folder is now empty (no other objects with this prefix)
                    response = self.s3_client.list_objects_v2(
                        Bucket=self.bucket_name, Prefix=folder_marker, MaxKeys=1
                    )

                    # If no contents found, delete the empty folder marker
                    if "Contents" not in response or len(response["Contents"]) == 0:
                        self.s3_client.delete_object(
                            Bucket=self.bucket_name, Key=folder_marker
                        )
                        logger.info(f"Cleaned up empty folder marker: {folder_marker}")
                    else:
                        # If folder still has contents, stop going up the hierarchy
                        break

                except ClientError as e:
                    if e.response["Error"]["Code"] == "404":
                        # Folder marker doesn't exist, continue
                        continue
                    else:
                        # Other error, log but don't fail the overall operation
                        logger.warning(
                            f"Error checking folder marker {folder_marker}: {str(e)}"
                        )
                        continue

        except Exception as e:
            # Log error but don't fail the overall move operation
            logger.warning(f"Error during empty folder cleanup: {str(e)}")


s3_provider = S3Provider()
