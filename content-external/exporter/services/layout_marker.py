"""The marker that says "this agency's destination holds no earlier layout".

WHY IT EXISTS. Finding the earlier object-store layout (a `metadata.json`
beside record-less chunks; sinks/object_store_sink.py) takes a listing of the
agency's `documents/`. The coordinator needs that answer before Gate 1, or a
quiet destination would skip every run and never migrate. But a quiet tick
is meant to cost one watermark query and one manifest read, not a listing of
the whole agency every hour. So once a listing finds nothing, this marker
records it and later runs skip the listing.

`{CONTENT_WORK_DIR}/_layout/{agency_id}.verified`, holding the agency, the
sink and when. Nothing here writes the earlier layout any more, so once
verified a destination stays verified; the marker is written only by a
listing that found nothing, never by the run that did the migration, so the
run after a migration confirms it with a listing of its own.

WHY THE FAILURE MODES ARE SAFE. A lost volume loses the marker, and the next
run lists again: one listing. A marker for another sink is ignored, so
switching CONTENT_SINK cannot vouch for a destination it never listed. One
that cannot be parsed is ignored too, never trusted.
"""

import json
import logging
import os
import tempfile
from contextlib import suppress
from pathlib import Path

from exporter.core.ids import validate_segment
from exporter.services.run_state import utc_now_iso

__all__ = ["LAYOUT_DIRNAME", "LayoutVerifiedMarker"]

logger = logging.getLogger(__name__)

LAYOUT_DIRNAME = "_layout"

_SUFFIX = ".verified"


class LayoutVerifiedMarker:
    """One agency's "no earlier layout" marker, for one sink."""

    def __init__(self, work_dir: Path, *, agency_id: str, sink_id: str) -> None:
        validate_segment("agency_id", agency_id)
        self._path = work_dir / LAYOUT_DIRNAME / f"{agency_id}{_SUFFIX}"
        self._agency_id = agency_id
        self._sink_id = sink_id

    @property
    def path(self) -> Path:
        return self._path

    def present(self) -> bool:
        """True when a readable marker for this agency AND this sink exists."""
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            logger.warning(
                "the layout marker at %s cannot be read; listing the destination again",
                self._path,
            )
            return False
        return (
            isinstance(raw, dict)
            and raw.get("agency_id") == self._agency_id
            and raw.get("sink_id") == self._sink_id
        )

    def create(self, run_id: str) -> None:
        """Write the marker. Atomic replace, so a crash leaves the old marker
        or the new one, never half of one. Losing it only costs a listing,
        so the directory is not fsynced."""
        directory = self._path.parent
        directory.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "agency_id": self._agency_id,
                "sink_id": self._sink_id,
                "run_id": run_id,
                "verified_at": utc_now_iso(),
            },
            sort_keys=True,
        )
        fd, tmp = tempfile.mkstemp(prefix=f".{self._path.name}.", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            with suppress(OSError):
                Path(tmp).unlink(missing_ok=True)
            raise
