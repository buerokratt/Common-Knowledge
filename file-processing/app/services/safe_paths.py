"""Checks for storage keys and local paths.

Keys and local paths reach this service from Ruuter flows, and parts of them come
from users: an uploaded file's name becomes the last segment of its key. Folder
downloads and zip jobs turn keys into local paths, so a key holding ``..`` or an
empty segment could write outside the target folder. Every key is checked here
before it is used, and every local path is resolved and kept inside its base.

This module imports neither boto3 nor the settings, so it can be tested alone.
"""

from collections.abc import Sequence
from pathlib import Path

from app.core.constants import (
    ASCII_DEL,
    ASCII_FIRST_PRINTABLE,
    FORBIDDEN_PATH_SEGMENTS,
    S3_URI_SCHEME,
)


class UnsafePathError(ValueError):
    """A storage key or local path that could leave its folder."""


def strip_s3_uri(path: str) -> str:
    """Return the key of ``s3://bucket/key``; return any other value unchanged."""
    if not path.startswith(S3_URI_SCHEME):
        return path
    bucket_and_key = path[len(S3_URI_SCHEME) :]
    bucket, separator, key = bucket_and_key.partition("/")
    return key if separator else bucket


def _reject_control_characters(value: str) -> None:
    if any(
        ord(char) < ASCII_FIRST_PRINTABLE or ord(char) == ASCII_DEL for char in value
    ):
        raise UnsafePathError(f"Path contains a control character: {value!r}")


def _check_segments(value: str) -> None:
    """Reject a relative, '/'-separated path that is not plain.

    A single trailing slash is allowed, since folder keys and prefixes end in one.
    A leading slash, an empty segment, '.', '..' and a backslash are not.
    """
    if not value:
        raise UnsafePathError("Path is empty")
    _reject_control_characters(value)
    if "\\" in value:
        raise UnsafePathError(f"Path contains a backslash: {value!r}")
    segments = value.split("/")
    if len(segments) > 1 and segments[-1] == "":
        segments = segments[:-1]
    if any(segment in FORBIDDEN_PATH_SEGMENTS for segment in segments):
        raise UnsafePathError(
            f"Path has an empty, '.' or '..' segment, or starts with '/': {value!r}"
        )


def validate_key(key: str) -> str:
    """Check a storage key, with or without ``s3://bucket/``, and return the bare key."""
    bare_key = strip_s3_uri(key)
    _check_segments(bare_key)
    return bare_key


def safe_join(base: Path | str, relative: str) -> Path:
    """Join a relative '/'-separated path to ``base`` and keep the result inside it.

    The result is resolved, so a symlink that points out of ``base`` is caught too.
    An empty ``relative`` is refused: it would name ``base`` itself, and a caller that
    deletes the result would delete the whole folder.
    """
    _check_segments(relative)
    base_resolved = Path(base).resolve()
    candidate = (base_resolved / relative).resolve()
    if candidate == base_resolved or not candidate.is_relative_to(base_resolved):
        raise UnsafePathError(f"Path leaves its folder: {relative!r}")
    return candidate


def resolve_under_roots(path: str, roots: Sequence[Path | str]) -> Path:
    """Resolve a local path and require it to sit inside one of ``roots``.

    A relative path is taken from the first root. An absolute path is kept as it is,
    which is how ``os.path.join`` treated it before: the scrapper and cleaning
    services send absolute paths under the scraped-data folder.
    """
    if not roots:
        raise UnsafePathError("No allowed folders configured")
    if not path:
        raise UnsafePathError("Path is empty")
    _reject_control_characters(path)
    if ".." in Path(path).parts:
        raise UnsafePathError(f"Path has a '..' segment: {path!r}")
    candidate = (Path(roots[0]).resolve() / path).resolve()
    for root in roots:
        root_resolved = Path(root).resolve()
        if candidate != root_resolved and candidate.is_relative_to(root_resolved):
            return candidate
    raise UnsafePathError(f"Path is outside the allowed folders: {path!r}")
