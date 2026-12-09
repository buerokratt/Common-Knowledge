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

WHILE A MIGRATION IS UNFINISHED (LegacyLayoutState). A document can stay in
the earlier layout for many runs: a row back in review, a document a guard
holds. Its metadata.json must stay until its chunks carry the record, so no
listing would find nothing, and without more state every quiet tick would
list the agency and walk CKB for as long as it waits. So a committed run that
migrated records what is still left, `{agency_id}.pending`: `remaining`, every
document still holding a metadata.json, and `waiting`, those among them whose
republish did not land. Later runs read `remaining` instead of listing, and
only the rest of it (a removal that failed) keeps Gate 1 from skipping. A
document only `waiting` is retried by any run that walks: a CKB change, or
the watermark a held-back document withholds.

`remaining` can only shrink: nothing writes a metadata.json any more. So a
record older than the destination (a run that failed before saving its own)
is a superset, which costs at most a republish and a `missing` removal. Once
it is empty the record goes, and the next run lists to confirm and writes the
`.verified` marker, as before. A lost, unreadable or other-sink record is
ignored: the next run lists.
"""

import json
import logging
import os
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from exporter.core.ids import validate_segment
from exporter.services.run_state import utc_now_iso

__all__ = [
    "LAYOUT_DIRNAME",
    "LayoutVerifiedMarker",
    "LegacyLayoutState",
    "PendingLegacyLayout",
]

logger = logging.getLogger(__name__)

LAYOUT_DIRNAME = "_layout"

_SUFFIX = ".verified"
_PENDING_SUFFIX = ".pending"


def _write_atomically(path: Path, payload: str) -> None:
    """Atomic replace, so a crash leaves the old file or the new one, never
    half of one. Losing it only costs a listing, so the directory is not
    fsynced."""
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            Path(tmp).unlink(missing_ok=True)
        raise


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
        """Write the marker, atomically."""
        _write_atomically(
            self._path,
            json.dumps(
                {
                    "agency_id": self._agency_id,
                    "sink_id": self._sink_id,
                    "run_id": run_id,
                    "verified_at": utc_now_iso(),
                },
                sort_keys=True,
            ),
        )


@dataclass(frozen=True)
class PendingLegacyLayout:
    """What a committed run left of a migration: every document still in the
    earlier layout, and those among them whose republish did not land."""

    remaining: frozenset[str]
    waiting: frozenset[str]


class LegacyLayoutState:
    """One agency's unfinished migration, for one sink; see the module
    docstring."""

    def __init__(self, work_dir: Path, *, agency_id: str, sink_id: str) -> None:
        validate_segment("agency_id", agency_id)
        self._path = work_dir / LAYOUT_DIRNAME / f"{agency_id}{_PENDING_SUFFIX}"
        self._agency_id = agency_id
        self._sink_id = sink_id

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> PendingLegacyLayout | None:
        """The record, or None when there is none to trust: absent,
        unreadable, malformed or another sink's. `waiting` is narrowed to
        `remaining`, so a hand-edited file cannot excuse anything else."""
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            logger.warning(
                "the pending layout record at %s cannot be read; listing the "
                "destination again",
                self._path,
            )
            return None
        if not (
            isinstance(raw, dict)
            and raw.get("agency_id") == self._agency_id
            and raw.get("sink_id") == self._sink_id
        ):
            return None
        remaining, waiting = raw.get("remaining"), raw.get("waiting")
        if not (
            isinstance(remaining, list)
            and isinstance(waiting, list)
            and all(isinstance(item, str) for item in (*remaining, *waiting))
        ):
            return None
        left = frozenset(remaining)
        return PendingLegacyLayout(remaining=left, waiting=frozenset(waiting) & left)

    def save(self, run_id: str, pending: PendingLegacyLayout) -> None:
        """Record what is left, atomically; an empty `remaining` clears it."""
        if not pending.remaining:
            self.clear()
            return
        _write_atomically(
            self._path,
            json.dumps(
                {
                    "agency_id": self._agency_id,
                    "sink_id": self._sink_id,
                    "run_id": run_id,
                    "recorded_at": utc_now_iso(),
                    "remaining": sorted(pending.remaining),
                    "waiting": sorted(pending.waiting & pending.remaining),
                },
                sort_keys=True,
            ),
        )

    def clear(self) -> None:
        self._path.unlink(missing_ok=True)
