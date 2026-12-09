"""D14 — ObjectStoreSink behaviour the shared conformance suite cannot reach.

tests/test_sink_conformance.py asserts the ContentSink contract against every
sink. This file covers what is specific to the object-store sink: that every
chunk blob carries its document's record and no record blob exists (a blob
indexer cannot join two blobs), how it rolls per-key outcomes up to one
answer per document, how it reports a store that fails part-way through a
delete, and that its prefix obeys rule 1.
"""

import dataclasses
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from exporter_fakes import InMemoryStore, make_row
from exporter_ops_world import LATER, OpsWorld, documents_prefix, text

from exporter.core.ids import make_chunk_id
from exporter.core.schemas import Chunk, DocumentRecord, TextSpan, to_json_dict
from exporter.sinks.base import DeleteOutcome, NotSupported, StoreError
from exporter.sinks.object_store_sink import (
    NOT_ATTEMPTED_REASON,
    ObjectStoreSink,
    roll_up,
)
from exporter.stores.base import StoreObject

AGENCY = "agency-1"


# --------------------------------------------------------------------------
# roll_up: one answer per document
# --------------------------------------------------------------------------


def test_a_failure_outranks_everything_and_keeps_its_reasons() -> None:
    outcome = DeleteOutcome(
        deleted=("k1",),
        missing=("k2",),
        deferred=("k3",),
        failed={"k4": "AccessDenied", "k5": "InternalError", "k6": "AccessDenied"},
    )
    assert roll_up("d1", outcome) == DeleteOutcome(
        failed={"d1": "delete-incomplete: AccessDenied, InternalError"}
    )


def test_a_rolled_up_failure_carries_a_bounded_number_of_reasons() -> None:
    outcome = DeleteOutcome(failed={f"k{n}": f"Code{n}" for n in range(10)})
    reason = roll_up("d1", outcome).failed["d1"]
    assert reason.count("Code") == 3


def test_deferred_outranks_deleted() -> None:
    outcome = DeleteOutcome(deleted=("k1",), deferred=("k2",))
    assert roll_up("d1", outcome) == DeleteOutcome(deferred=("d1",))


def test_deleted_outranks_missing() -> None:
    outcome = DeleteOutcome(deleted=("k1",), missing=("k2",))
    assert roll_up("d1", outcome) == DeleteOutcome(deleted=("d1",))


@pytest.mark.parametrize(
    "outcome", [DeleteOutcome(missing=("k1", "k2")), DeleteOutcome()]
)
def test_missing_only_when_nothing_was_there(outcome: DeleteOutcome[str]) -> None:
    assert roll_up("d1", outcome) == DeleteOutcome(missing=("d1",))


# --------------------------------------------------------------------------
# A store that fails part-way through a delete
# --------------------------------------------------------------------------


class _FlakyStore(InMemoryStore):
    """Raises a whole-call StoreError — the kind delete_many may raise —
    when listing a matching prefix or deleting a matching key."""

    def __init__(
        self, *, fail_list_containing: str = "", fail_delete_containing: str = ""
    ) -> None:
        super().__init__()
        self.fail_list_containing = fail_list_containing
        self.fail_delete_containing = fail_delete_containing

    def _list_keys(self, prefix: str) -> Iterator[StoreObject]:
        if self.fail_list_containing and self.fail_list_containing in prefix:
            raise StoreError("InjectedOutage (HTTP 503)")
        return super()._list_keys(prefix)

    def _delete_many(self, keys: tuple[str, ...]) -> DeleteOutcome[str]:
        if self.fail_delete_containing and any(
            self.fail_delete_containing in key for key in keys
        ):
            raise StoreError("InjectedOutage (HTTP 503)")
        return super()._delete_many(keys)


def _sink(store: InMemoryStore, prefix: str = "content") -> ObjectStoreSink:
    return ObjectStoreSink(
        store=store, prefix=prefix, agency_id=AGENCY, sink_id="object_store"
    )


def _record(document_id: str, count: int) -> DocumentRecord:
    return DocumentRecord(
        document_id=document_id,
        source_base_id="s1",
        content_origin="cleaned",
        source_url="https://www.eesti.ee/teenus",
        source={
            "page_title": "Õppetoetus",
            "file_type": ".html",
            "metadata": {"cleaned": True, "language": "et"},
        },
        raw_sha256="r" * 64,
        content_sha256="c" * 64,
        metadata_sha256="m" * 64,
        chunk_count=count,
        synced_at="2026-10-01T00:00:00Z",
    )


def _chunks(document_id: str, count: int) -> list[Chunk]:
    return [
        Chunk(
            chunk_id=make_chunk_id(AGENCY, document_id, ordinal),
            document_id=document_id,
            ordinal=ordinal,
            text=f"lõik {ordinal}",
            span=TextSpan(ordinal * 10, ordinal * 10 + 6),
        )
        for ordinal in range(count)
    ]


def _publish(sink: ObjectStoreSink, document_id: str, count: int = 2) -> None:
    outcome = sink.upsert_document(
        _record(document_id, count), _chunks(document_id, count)
    )
    assert outcome.published


def _blob(store: InMemoryStore, document_id: str, ordinal: int) -> dict[str, object]:
    key = f"content/agencies/{AGENCY}/documents/{document_id}/chunks/{ordinal:05d}.json"
    payload = store.get_bytes(key)
    assert payload is not None
    blob = json.loads(payload)
    assert isinstance(blob, dict)
    return blob


# --------------------------------------------------------------------------
# Every chunk blob carries its record; no record blob exists
# --------------------------------------------------------------------------


def test_every_chunk_blob_carries_the_whole_record_and_no_record_blob_is_written() -> (
    None
):
    """A blob indexer reads one blob as one search document and cannot join
    two: each chunk must stand alone, and a record blob beside the chunks
    would be indexed as a junk document of its own."""
    store = InMemoryStore()
    sink = _sink(store)
    record, chunks = _record("d1", 3), _chunks("d1", 3)

    assert sink.upsert_document(record, chunks).published

    keys = sorted(store.objects)
    assert keys == [
        f"content/agencies/{AGENCY}/documents/d1/chunks/{n:05d}.json" for n in range(3)
    ]
    expected_record = to_json_dict(record)
    assert isinstance(expected_record, dict)
    for chunk in chunks:
        blob = _blob(store, "d1", chunk.ordinal)
        assert blob == {
            **expected_record,
            "agency_id": AGENCY,
            "chunk_id": chunk.chunk_id,
            "ordinal": chunk.ordinal,
            "text": chunk.text,
            "span": {"start": chunk.span.start, "end": chunk.span.end},
        }
    # Flat: the indexer maps fields by name, the sidecar under /source/...
    first = _blob(store, "d1", 0)
    assert first["source_url"] == "https://www.eesti.ee/teenus"
    assert first["source"] == {
        "page_title": "Õppetoetus",
        "file_type": ".html",
        "metadata": {"cleaned": True, "language": "et"},
    }


def test_a_record_field_never_shadows_a_chunk_field() -> None:
    """The chunk blob is the record plus the chunk's own fields; a record
    field of the same name would be overwritten silently, so none exists."""
    record_fields = {field.name for field in dataclasses.fields(DocumentRecord)}
    assert record_fields.isdisjoint(
        {"agency_id", "chunk_id", "ordinal", "text", "span"}
    )


def test_the_sink_declares_no_metadata_only_merge_and_refuses_one() -> None:
    sink = _sink(InMemoryStore())
    assert sink.capabilities.supports_metadata_only_merge is False
    assert sink.capabilities.record_in_chunks is True
    with pytest.raises(NotSupported):
        sink.upsert_document(_record("d1", 2), None)


def test_a_document_with_no_chunks_writes_nothing() -> None:
    store = InMemoryStore()
    sink = _sink(store)

    outcome = sink.upsert_document(_record("d1", 0), [])

    assert outcome.published
    assert store.objects == {}
    assert sink.read_document("d1") is None


def test_a_metadata_change_rewrites_every_chunk_and_is_counted(
    tmp_path: Path,
) -> None:
    """L8 end to end: the coordinator cannot merge metadata into this sink,
    so it re-pushes the document in full, every chunk carries the new
    record, and the run reports the cost."""
    world = OpsWorld(tmp_path=tmp_path)
    body = text(30)
    world.publish(("d1", body))
    keys = world.keys_of("d1")
    assert len(keys) >= 2
    row = make_row("d1", updated_at=LATER)
    world.source.put(
        row, body, sidecar={"source_url": row.url, "page_title": "Uus pealkiri"}
    )

    report = world.export("run-1")

    assert report.outcome == "success"
    assert (report.metadata_changed_count, report.metadata_full_repush_count) == (1, 1)
    assert world.keys_of("d1") == keys
    for key in keys:
        payload = world.store.get_bytes(key)
        assert payload is not None
        assert json.loads(payload)["source"]["page_title"] == "Uus pealkiri"
    assert not any(key.endswith("metadata.json") for key in world.store.objects)


def test_a_tail_delete_that_reaches_chunk_zero_deletes_it_last() -> None:
    """A document that now has no chunks loses all of them; chunk 00000
    carries the declared count and goes only once the rest are gone (F4)."""
    store = InMemoryStore()
    sink = _sink(store)
    _publish(sink, "d1", count=3)
    store.calls.clear()

    outcome = sink.delete_chunks("d1", [0, 1, 2])

    assert sorted(outcome.deleted) == [0, 1, 2]
    deleted = [target for verb, target in store.calls if verb == "delete"]
    assert len(deleted) == 2
    assert deleted[-1] == (f"content/agencies/{AGENCY}/documents/d1/chunks/00000.json",)
    assert store.objects == {}


def test_chunk_zero_is_held_while_a_later_chunk_will_not_delete() -> None:
    store = InMemoryStore()
    sink = _sink(store)
    _publish(sink, "d1", count=3)
    store.fail_delete_keys.add(
        f"content/agencies/{AGENCY}/documents/d1/chunks/00002.json"
    )

    outcome = sink.delete_chunks("d1", [0, 1, 2])

    assert outcome.deleted == (1,)
    assert set(outcome.failed) == {0, 2}
    probe = sink.read_document("d1")
    assert probe is not None
    assert probe.record_present
    assert probe.chunk_ordinals == (0, 2)


def test_a_legacy_record_blob_is_a_stray_never_a_document() -> None:
    """A destination written before chunks carried their record still holds
    a metadata.json per document. It is not counted, and it goes with its
    document."""
    store = InMemoryStore()
    sink = _sink(store)
    _publish(sink, "d1")
    legacy = documents_prefix("d1") + "/metadata.json"
    orphan = documents_prefix("record-only") + "/metadata.json"
    store.put_bytes(legacy, b"{}")
    store.put_bytes(orphan, b"{}")

    listed = [probe.document_id for probe in sink.list_documents()]
    assert listed == ["d1"]

    assert sink.delete_documents(["d1"]) == DeleteOutcome(deleted=("d1",))
    assert store.get_bytes(legacy) is None
    assert sink.holds_agency_content() is False
    assert sink.delete_agency(AGENCY).is_complete
    assert store.objects == {}


def test_a_store_failure_keeps_earlier_outcomes_and_fails_the_rest() -> None:
    """Raising would hide that d1 is already gone; the journal needs to know
    exactly which documents to retry."""
    store = _FlakyStore(fail_list_containing="/documents/d2/")
    sink = _sink(store)
    for document_id in ("d1", "d2", "d3"):
        _publish(sink, document_id)

    outcome = sink.delete_documents(["d1", "d2", "d3"])

    assert outcome.deleted == ("d1",)
    assert set(outcome.failed) == {"d2", "d3"}
    assert "InjectedOutage" in outcome.failed["d2"]
    assert outcome.failed["d3"] == NOT_ATTEMPTED_REASON
    # d3 was never touched, so it is still whole.
    probe = sink.read_document("d3")
    assert probe is not None
    assert probe.record_present
    assert probe.chunk_count == 2


def test_a_record_delete_that_fails_after_the_contents_reports_the_agency_failed() -> (
    None
):
    """Chunk 00000 carries the record and goes last; when that delete fails,
    the other chunks are gone and the anchor is still there."""
    store = _FlakyStore(fail_delete_containing="/chunks/00000.json")
    sink = _sink(store)
    _publish(sink, "d1", count=3)

    outcome = sink.delete_agency(AGENCY)

    assert set(outcome.failed) == {AGENCY}
    probe = sink.read_document("d1")
    assert probe is not None
    assert probe.record_present
    assert probe.chunk_ordinals == (0,)


def test_a_pseudo_directory_entry_is_not_deleted_as_an_object() -> None:
    """A gateway's rendering of a prefix is not an object; sending it to a
    delete would cost a request and, on some gateways, an error that holds
    the record back forever."""
    store = InMemoryStore()
    sink = _sink(store)
    _publish(sink, "d1")
    pseudo = "content/agencies/agency-1/documents/d1/chunks/"
    store.put_bytes(pseudo, b"")
    store.calls.clear()

    assert sink.delete_documents(["d1"]) == DeleteOutcome(deleted=("d1",))
    deleted: list[object] = []
    for verb, target in store.calls:
        if verb == "delete":
            assert isinstance(target, tuple)
            deleted.extend(target)
    assert pseudo not in deleted
    assert store.get_bytes(pseudo) == b""


# --------------------------------------------------------------------------
# Rule 1
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prefix", ["scrapped-data", "uploads/scrapped-data", "content/Scrapped-Data"]
)
def test_the_sink_refuses_a_prefix_inside_the_scraped_tree(prefix: str) -> None:
    with pytest.raises(ValueError, match="rule 1"):
        _sink(InMemoryStore(), prefix)
