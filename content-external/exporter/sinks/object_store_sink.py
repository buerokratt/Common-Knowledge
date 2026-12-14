"""The object-store sink — D0's verbs over an ExternalStoreClient (D14).

The coordinator never sees a key. This class owns everything that makes an
object store look like a destination for documents:

- THE KEY LAYOUT (D8). Keys come only from core/ids.py's builder:
      {prefix}/agencies/{agency_id}/documents/{document_id}/chunks/{ordinal:05d}.json
  and nothing else: there is NO separate metadata blob. A blob indexer
  (Azure AI Search) reads one blob as one search document and cannot join
  two, so every chunk blob is self-describing. It carries the document's
  whole record (DocumentRecord, flat, the sidecar nested under `source`)
  plus `agency_id` and the chunk's own fields — see `_chunk_blob`. The
  constructor checks that the builder's keys parse back with this module's
  parser, so a template change that the parser does not follow fails at
  construction rather than in a sweep.

- CHUNK 00000 IS THE ANCHOR. Where the layout needs "the record" — the
  newest declared chunk_count (J5), whether a document's record is present,
  what is written first and deleted last — chunk 00000 stands in for it.
  A document with no chunks therefore leaves no footprint at all, which is
  what `record_in_chunks` declares.

- PARSE, NEVER COUNT (D12). Some S3-compatible gateways list pseudo-directory
  entries. Every listed key is parsed against the layout, and only a match for
  `chunks/([0-9]{5})\\.json` is read as a chunk — counting entries would make
  a sweep treat a directory as a chunk and delete live content. A legacy
  `metadata.json` from the earlier layout is a stray: never counted, and
  removed with its document.

- THE EARLIER LAYOUT MIGRATES ITSELF. A destination exported before chunks
  carried the record still holds record-less chunks and one `metadata.json`
  per document, and an unchanged document is never re-sent.
  `legacy_record_documents` lists the documents with a `metadata.json`; the
  coordinator republishes each (so its chunks carry the record) and then
  calls `remove_legacy_records`, which can only ever name `metadata.json`
  keys (services/publish_service.py, "THE EARLIER OBJECT-STORE LAYOUT").

- PUBLISH ORDER (F3). Chunks in ordinal order, so chunk 00000 — with the
  newest record — is written first. Every chunk carries its record, so no
  chunk is ever readable without it. A write that fails part-way can leave
  chunk 00000 on the new record and later chunks on the old one; the manifest
  does not advance, so the next run rewrites the same keys.

- DELETE ORDER (F4). Everything under a document except its chunk 00000 goes
  first — its other chunks, and any stray object that does not parse — and
  chunk 00000 only once all of that is confirmed gone. So the declared count
  stays readable for as long as anything it describes might, and a purge
  reported complete has left nothing behind. Pseudo-directory entries (keys
  ending in "/") are skipped: they are a gateway's rendering of a prefix, not
  objects.

- NO METADATA-ONLY MERGE (L8). With the record on every chunk, a metadata
  change rewrites every chunk. The sink says so (`supports_metadata_only_merge
  =False`), and the coordinator re-pushes the document in full and counts it,
  rather than a "cheap" path quietly becoming an expensive one.

- DELETES REPORT, NOT RAISE, ONCE STARTED. If the store fails part-way
  through `delete_documents`, the documents already handled keep their
  outcomes and the failing one and every one after it are reported failed, so
  the deferred-deletion journal retries exactly those. Deleting needs a
  listing to find a document's chunks, so a store without `can_list` refuses
  `delete_documents` with NotSupported before touching anything; such a store
  can still take tail deletes, which arrive as coordinates.

- TAIL DELETES BY COORDINATE (C16). `delete_chunks` receives (document_id,
  ordinals) and renders keys here; the diff never sees a key.

WHAT IT NEVER TOUCHES. `_control/` (the manifest at
`_control/manifests/{agency_id}/manifest.json`, and the deletion journals)
belongs to the manifest store (D16). When that store is inherited (D17) they
share this prefix, so `delete_agency` is scoped to `documents/` and cannot
remove the manifest that records the purge. The manifest is kept out of
`agencies/` because that folder is the Azure AI Search data source and must
hold chunk blobs only; a legacy `agencies/{agency_id}/manifest.json` from
before the move sits outside `documents/` too, and is the manifest store's to
migrate.

`sweep_stale` is not supported. A listable sink sweeps orphans by the ordinal
tail rule — list a document's chunks, drop ordinals >= chunk_count (J5) — which
needs no timestamp. The `synced_at` sweep is the non-listable path (L10). The
tail rule lives in services/reconcile_service.py, over `list_documents`, which
reports each document's chunks and the chunk_count its chunk 00000 declares.
"""

import json
import re
from collections.abc import Hashable, Iterator
from datetime import datetime
from typing import Any

from exporter.core.ids import document_chunk_key, validate_prefix
from exporter.core.schemas import Chunk, DocumentRecord, to_json_dict
from exporter.sinks.base import (
    ContentSink,
    DocumentProbe,
    NotSupported,
    SinkCapabilities,
    StoreError,
    UpsertOutcome,
    UpsertStatus,
)
from exporter.stores.base import DeleteOutcome, ExternalStoreClient

__all__ = [
    "ANCHOR_ORDINAL",
    "MAX_CONCURRENCY",
    "NOT_ATTEMPTED_REASON",
    "ObjectStoreSink",
    "roll_up",
]

# The key remainder after `.../documents/`: one document segment, then one
# five-digit chunk. Anything else — a legacy metadata.json included — is not
# ours to count. [0-9], not \d: \d also matches non-ASCII digits, and a listed
# key that parsed as an ordinal would be "deleted" through a rebuilt ASCII key
# that does not exist.
_DOCUMENT_KEY = re.compile(r"(?P<document_id>[^/]+)/chunks/(?P<ordinal>[0-9]{5})\.json")

# The record object the earlier layout wrote beside each document's chunks,
# which then carried no record. Never written now; found and removed by the
# coordinator's migration (legacy_record_documents / remove_legacy_records).
_LEGACY_RECORD_NAME = "metadata.json"
_LEGACY_RECORD_KEY = re.compile(r"(?P<document_id>[^/]+)/metadata\.json")

# The chunk that stands in for the document's record (module docstring).
ANCHOR_ORDINAL = 0

# What a chunk blob adds to the record. A DocumentRecord field of the same
# name would be overwritten silently, so `_chunk_blob` refuses one.
_CHUNK_FIELDS = ("agency_id", "chunk_id", "ordinal", "text", "span")

# Reported for a chunk 00000 held back because chunks after it are not yet
# confirmed deleted (F4).
_ANCHOR_HELD_REASON = "contents-not-deleted"

_LAYOUT_PROBE_DOCUMENT = "layout-probe"
_LAYOUT_PROBE_ORDINAL = 7

# How many distinct per-key reasons a rolled-up failure carries.
_MAX_ROLLED_UP_REASONS = 3

# Reported for each document a failed store call left unattempted.
NOT_ATTEMPTED_REASON = "not-attempted-after-store-error"

# F16. An object store absorbs 8-16 parallel writers without self-inflicted
# throttling, and each in-flight document is a handful of small PUTs. The top
# of that range, so EXPORT_CONCURRENCY (itself capped at 16) is what decides.
MAX_CONCURRENCY = 16


def roll_up[T: Hashable](item: T, outcome: DeleteOutcome[str]) -> DeleteOutcome[T]:
    """Collapse a per-key outcome into one answer for `item` (a document id,
    or the agency id for a whole-agency delete).

    Failed beats deferred beats deleted, and `missing` only when every key was
    already gone — so a document is reported deleted only when nothing of it
    could still be partially present. A failure keeps the keys' own reasons
    (error codes), so the journal says why and not only that.
    """
    if outcome.failed:
        reasons = sorted(set(outcome.failed.values()))[:_MAX_ROLLED_UP_REASONS]
        return DeleteOutcome(failed={item: f"delete-incomplete: {', '.join(reasons)}"})
    if outcome.deferred:
        return DeleteOutcome(deferred=(item,))
    if outcome.deleted:
        return DeleteOutcome(deleted=(item,))
    return DeleteOutcome(missing=(item,))


class ObjectStoreSink(ContentSink):
    """Documents as blobs: one self-describing blob per chunk, no record blob."""

    def __init__(
        self,
        *,
        store: ExternalStoreClient,
        prefix: str,
        agency_id: str,
        sink_id: str,
    ) -> None:
        super().__init__(agency_id=agency_id, sink_id=sink_id)
        self._store = store
        self._prefix = validate_prefix(prefix)
        probe_key = self._chunk_key(_LAYOUT_PROBE_DOCUMENT, _LAYOUT_PROBE_ORDINAL)
        suffix = f"{_LAYOUT_PROBE_DOCUMENT}/chunks/{_LAYOUT_PROBE_ORDINAL:05d}.json"
        if not probe_key.endswith("/" + suffix):
            raise ValueError(
                f"unexpected chunk key layout {probe_key!r}; this sink's "
                "parser and core/constants.py's key templates have diverged"
            )
        self._documents_prefix = probe_key[: -len(suffix)]
        self._assert_layout_round_trips()

    @property
    def store(self) -> ExternalStoreClient:
        """The store underneath. For tests and the conformance harness; the
        coordinator never reaches for it."""
        return self._store

    @property
    def capabilities(self) -> SinkCapabilities:
        """Derived from the store, honestly: every capability that needs a
        listing is only as real as the store's `can_list`. D0 has no field
        for whole-document deletes, which also need one — `can_list=False`
        is the declaration that `delete_documents` raises NotSupported.

        No metadata-only merge: every chunk carries the record, so a
        metadata change rewrites them all (L8, module docstring)."""
        store = self._store.capabilities
        return SinkCapabilities(
            can_list=store.can_list,
            can_read_back=store.can_read and store.can_list,
            supports_metadata_only_merge=False,
            supports_batch_delete=store.supports_batch_delete,
            atomic_per_document=False,
            supports_agency_scoped_delete=store.can_list,
            max_concurrency=MAX_CONCURRENCY,
            record_in_chunks=True,
        )

    # -- layout ------------------------------------------------------------

    def _chunk_key(self, document_id: str, ordinal: int) -> str:
        return document_chunk_key(self._prefix, self.agency_id, document_id, ordinal)

    def _anchor_key(self, document_id: str) -> str:
        """Chunk 00000: the chunk that stands in for the document's record."""
        return self._chunk_key(document_id, ANCHOR_ORDINAL)

    def _document_prefix(self, document_id: str) -> str:
        return f"{self._documents_prefix}{document_id}/"

    def _chunk_prefix(self, document_id: str) -> str:
        return f"{self._document_prefix(document_id)}chunks/"

    def _parse(self, key: str) -> tuple[str, int] | None:
        """(document_id, ordinal) for a chunk, None for anything else — a
        pseudo-directory, a stray object, a legacy metadata.json."""
        if not key.startswith(self._documents_prefix):
            return None
        match = _DOCUMENT_KEY.fullmatch(key[len(self._documents_prefix) :])
        if match is None:
            return None
        return match["document_id"], int(match["ordinal"])

    def _assert_layout_round_trips(self) -> None:
        document = _LAYOUT_PROBE_DOCUMENT
        for ordinal in (ANCHOR_ORDINAL, _LAYOUT_PROBE_ORDINAL):
            if self._parse(self._chunk_key(document, ordinal)) != (document, ordinal):
                raise ValueError(
                    "the object-store sink cannot parse the keys core/ids.py "
                    "builds; update its parser alongside the key templates"
                )

    def _chunk_ordinals(self, document_id: str) -> list[int]:
        ordinals: list[int] = []
        for obj in self._store.list_keys(self._chunk_prefix(document_id)):
            parsed = self._parse(obj.key)
            if parsed is not None and parsed[0] == document_id:
                ordinals.append(parsed[1])
        return sorted(ordinals)

    def _chunk_blob(self, record: dict[str, Any], chunk: Chunk) -> dict[str, Any]:
        """One chunk's blob: the document's whole record, flat, plus
        `agency_id` and the chunk's own fields.

        Self-describing because a blob indexer cannot join it to anything
        else. `record` is `to_json_dict(DocumentRecord)`, computed once per
        document; its `document_id` is the chunk's, which the base class has
        already checked. A record field that a chunk field would overwrite
        is refused rather than silently lost.
        """
        clash = record.keys() & set(_CHUNK_FIELDS)
        if clash:
            raise ValueError(
                f"DocumentRecord field(s) {sorted(clash)} collide with the "
                "chunk blob's own fields; rename one side"
            )
        return {
            **record,
            "agency_id": self.agency_id,
            "chunk_id": chunk.chunk_id,
            "ordinal": chunk.ordinal,
            "text": chunk.text,
            "span": to_json_dict(chunk.span),
        }

    # -- hooks -------------------------------------------------------------

    def _upsert_document(
        self, record: DocumentRecord, chunks: tuple[Chunk, ...] | None
    ) -> UpsertOutcome:
        if chunks is None:
            # The base class refuses this already (supports_metadata_only_merge
            # is False); repeated so the hook cannot be reached around it.
            raise NotSupported(
                "the object-store sink has no metadata-only merge: every chunk "
                "carries the record, so a metadata change rewrites them all"
            )
        record_fields = to_json_dict(record)
        if not isinstance(record_fields, dict):  # narrowing: always a dict
            raise TypeError("a DocumentRecord must serialise to an object")
        written = 0
        try:
            # F3: ordinal order, so chunk 00000 — the anchor — goes first.
            for chunk in chunks:
                self._store.put_json(
                    self._chunk_key(record.document_id, chunk.ordinal),
                    self._chunk_blob(record_fields, chunk),
                )
                written += 1
        except NotSupported:
            raise
        except StoreError as exc:
            # The chunks written so far stay, each with its record, possibly
            # beside older chunks still on the previous record. That is safe
            # for F3 (no chunk lacks a record) and the manifest does not
            # advance, so the next run rewrites the same keys — idempotent by
            # construction.
            return UpsertOutcome(
                document_id=record.document_id,
                status=(
                    UpsertStatus.FAILED_PERMANENT
                    if exc.permanent
                    else UpsertStatus.FAILED_RETRYABLE
                ),
                chunks_written=written,
                metadata_only=False,
                detail=str(exc),
            )
        return UpsertOutcome(
            document_id=record.document_id,
            status=UpsertStatus.PUBLISHED,
            chunks_written=written,
            metadata_only=False,
        )

    def _delete_documents(self, document_ids: tuple[str, ...]) -> DeleteOutcome[str]:
        if not self._store.capabilities.can_list:
            raise NotSupported(
                "deleting a whole document needs a listing to find its chunks, "
                "and this sink's store does not declare can_list"
            )
        per_document: list[DeleteOutcome[str]] = []
        for index, document_id in enumerate(document_ids):
            try:
                per_document.append(self._delete_document(document_id))
            except NotSupported:
                raise
            except StoreError as exc:
                # Keep what is already done; journal the rest (module docstring).
                per_document.append(DeleteOutcome(failed={document_id: str(exc)}))
                per_document.append(
                    DeleteOutcome(
                        failed=dict.fromkeys(
                            document_ids[index + 1 :], NOT_ATTEMPTED_REASON
                        )
                    )
                )
                break
        return DeleteOutcome.combine(*per_document)

    def _delete_document(self, document_id: str) -> DeleteOutcome[str]:
        """One document: everything but its chunk 00000 — other chunks and
        strays, a legacy metadata.json included — then chunk 00000 (F4)."""
        anchor_key = self._anchor_key(document_id)
        contents = [
            obj.key
            for obj in self._store.list_keys(self._document_prefix(document_id))
            if obj.key != anchor_key and not obj.key.endswith("/")
        ]
        outcome = self._store.delete_many(contents)
        # F4: the anchor stays for as long as anything else of it might.
        if outcome.is_complete:
            outcome = DeleteOutcome.combine(
                outcome, self._store.delete_many([anchor_key])
            )
        return roll_up(document_id, outcome)

    def _delete_chunks(
        self, document_id: str, ordinals: tuple[int, ...]
    ) -> DeleteOutcome[int]:
        """Tail chunks by ordinal. A tail that reaches chunk 00000 (the
        document now has no chunks) deletes it last, and only once the rest
        are confirmed gone (F4)."""
        others = tuple(ordinal for ordinal in ordinals if ordinal != ANCHOR_ORDINAL)
        outcome = self._delete_ordinals(document_id, others)
        if ANCHOR_ORDINAL in ordinals:
            anchor: DeleteOutcome[int] = (
                self._delete_ordinals(document_id, (ANCHOR_ORDINAL,))
                if outcome.is_complete
                else DeleteOutcome(failed={ANCHOR_ORDINAL: _ANCHOR_HELD_REASON})
            )
            outcome = DeleteOutcome.combine(outcome, anchor)
        return outcome

    def _delete_ordinals(
        self, document_id: str, ordinals: tuple[int, ...]
    ) -> DeleteOutcome[int]:
        by_key = {
            self._chunk_key(document_id, ordinal): ordinal for ordinal in ordinals
        }
        outcome = self._store.delete_many(by_key)
        return DeleteOutcome(
            deleted=tuple(by_key[key] for key in outcome.deleted),
            missing=tuple(by_key[key] for key in outcome.missing),
            deferred=tuple(by_key[key] for key in outcome.deferred),
            failed={by_key[key]: reason for key, reason in outcome.failed.items()},
        )

    def _delete_agency(self) -> DeleteOutcome[str]:
        """Everything under `documents/` — every object but the chunk 00000s
        first (other chunks and strays alike), then the chunk 00000 of each
        document whose other objects all went. Never the manifest or
        _control/."""
        contents: list[str] = []
        # Object key -> the document segment it sits under, if any.
        owner: dict[str, str] = {}
        anchor_keys: dict[str, str] = {}
        for obj in self._store.list_keys(self._documents_prefix):
            if obj.key.endswith("/"):
                continue
            parsed = self._parse(obj.key)
            if parsed is not None and parsed[1] == ANCHOR_ORDINAL:
                anchor_keys[parsed[0]] = obj.key
                continue
            contents.append(obj.key)
            remainder = obj.key[len(self._documents_prefix) :]
            if "/" in remainder:
                owner[obj.key] = remainder.split("/", 1)[0]

        # A failure here raises with nothing deleted, so raising loses nothing.
        contents_outcome = self._store.delete_many(contents)
        blocked = {owner[key] for key in contents_outcome.unresolved if key in owner}
        try:
            anchor_outcome = self._store.delete_many(
                key
                for document_id, key in anchor_keys.items()
                if document_id not in blocked
            )
        except NotSupported:
            raise
        except StoreError as exc:
            # The contents are already gone; the agency is still not.
            return DeleteOutcome(failed={self.agency_id: str(exc)})
        # Anchors held back by an unfinished delete count as failed, so the
        # agency is not reported gone while any of it is still present.
        held_back: DeleteOutcome[str] = DeleteOutcome(
            failed={
                key: _ANCHOR_HELD_REASON
                for document_id, key in anchor_keys.items()
                if document_id in blocked
            }
        )
        return roll_up(
            self.agency_id,
            DeleteOutcome.combine(contents_outcome, anchor_outcome, held_back),
        )

    def _sweep_stale(
        self, before: datetime, keep: frozenset[str]
    ) -> DeleteOutcome[str]:
        raise NotSupported(
            "the object-store sink sweeps orphans by the ordinal tail rule "
            "(reconcile's repair: list_documents + delete_chunks, J5); the "
            "synced_at sweep is the non-listable sinks' path (L10)"
        )

    def _holds_agency_content(self) -> bool:
        """F21. The first listed key that parses as a chunk answers; a
        pseudo-directory or a stray (a legacy metadata.json included) does
        not (D12). Scoped to `documents/`, so an inherited manifest beside it
        never counts."""
        return any(
            self._parse(obj.key) is not None
            for obj in self._store.list_keys(self._documents_prefix)
        )

    def _list_documents(self) -> Iterator[DocumentProbe]:
        """One listing of `documents/`, every key parsed (D12): chunks are
        grouped by document, and anything else — a pseudo-directory, a stray
        object — is not ours to count. The record is present when chunk
        00000 is, and that chunk is then read for the chunk_count it
        declares, the ground J5's tail rule stands on; one that cannot be
        read or does not parse declares nothing, which a repair treats as
        "do not touch"."""
        ordinals: dict[str, list[int]] = {}
        for obj in self._store.list_keys(self._documents_prefix):
            parsed = self._parse(obj.key)
            if parsed is None:
                continue
            document_id, ordinal = parsed
            ordinals.setdefault(document_id, []).append(ordinal)
        for document_id in sorted(ordinals):
            present = sorted(ordinals[document_id])
            anchored = ANCHOR_ORDINAL in present
            yield DocumentProbe(
                document_id=document_id,
                record_present=anchored,
                chunk_count=len(present),
                chunk_ordinals=tuple(present),
                declared_chunk_count=(
                    self._declared_chunk_count(document_id) if anchored else None
                ),
            )

    def _declared_chunk_count(self, document_id: str) -> int | None:
        """The chunk_count a document's chunk 00000 states, or None when it
        cannot be read or says nothing usable. A store error propagates: a
        reconcile that cannot read the destination must not report it."""
        if not self._store.capabilities.can_read:
            return None
        payload = self._store.get_bytes(self._anchor_key(document_id))
        if payload is None:
            return None
        try:
            record = json.loads(payload)
        except ValueError:
            return None
        count = record.get("chunk_count") if isinstance(record, dict) else None
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
        return count

    def _legacy_record_documents(self) -> frozenset[str]:
        """One listing of `documents/`: every document with a
        `metadata.json` directly under it, the earlier layout's record object.
        A store that cannot list cannot look, so it raises NotSupported rather
        than answer "none": an empty answer is what the coordinator's layout
        marker records as verified, and nothing was listed to verify."""
        if not self._store.capabilities.can_list:
            raise NotSupported(
                "finding the earlier layout needs a listing, and this sink's "
                "store does not declare can_list"
            )
        found: set[str] = set()
        for obj in self._store.list_keys(self._documents_prefix):
            match = _LEGACY_RECORD_KEY.fullmatch(obj.key[len(self._documents_prefix) :])
            if obj.key.startswith(self._documents_prefix) and match is not None:
                found.add(match["document_id"])
        return frozenset(found)

    def _remove_legacy_records(
        self, document_ids: tuple[str, ...]
    ) -> DeleteOutcome[str]:
        """Each document's `metadata.json`, and never anything else: the key
        is rendered here from the document id, so a chunk cannot be named."""
        by_key = {
            f"{self._document_prefix(document_id)}{_LEGACY_RECORD_NAME}": document_id
            for document_id in document_ids
        }
        outcome = self._store.delete_many(by_key)
        return DeleteOutcome(
            deleted=tuple(by_key[key] for key in outcome.deleted),
            missing=tuple(by_key[key] for key in outcome.missing),
            deferred=tuple(by_key[key] for key in outcome.deferred),
            failed={by_key[key]: reason for key, reason in outcome.failed.items()},
        )

    def _read_document(self, document_id: str) -> DocumentProbe | None:
        ordinals = tuple(self._chunk_ordinals(document_id))
        if not ordinals:
            return None
        return DocumentProbe(
            document_id=document_id,
            record_present=ANCHOR_ORDINAL in ordinals,
            chunk_count=len(ordinals),
            chunk_ordinals=ordinals,
        )
