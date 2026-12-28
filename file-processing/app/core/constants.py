"""Fixed values shared by the file-processing services.

Values that change per deployment belong in ``config.py``, not here. This module
imports nothing, so ``safe_paths`` can still be tested without boto3 or settings.
"""

S3_URI_SCHEME = "s3://"

# Path segments that could leave a folder or make a key ambiguous.
FORBIDDEN_PATH_SEGMENTS = frozenset({"", ".", ".."})

# ASCII control characters are those below the first printable one, plus DEL.
ASCII_FIRST_PRINTABLE = 0x20
ASCII_DEL = 0x7F

HASH_CHUNK_BYTES = 1024 * 1024
# One object at a time is held while it is added; larger ones spill to disk.
SPOOL_MAX_BYTES = 8 * 1024 * 1024
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
# Unix mode bits in the high word, as make_archive wrote them.
ZIP_FILE_ATTRS = 0o100644 << 16
ZIP_DIR_ATTRS = (0o040755 << 16) | 0x10
