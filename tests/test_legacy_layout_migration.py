"""The earlier object-store layout migrates itself (#500's follow-up).

Before chunks carried their document's record, the object-store sink wrote
record-less chunks plus `documents/<id>/metadata.json`. An unchanged document
is never re-sent, so without a migration such a destination keeps that shape
for good, and Azure AI Search keeps indexing every metadata.json as a junk
document. The coordinator finds those documents, republishes them so every
chunk carries the record, then removes the metadata.json, with no operator
step (services/publish_service.py, "THE EARLIER OBJECT-STORE LAYOUT").
"""

import json
import logging
import shutil
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from exporter_fakes import FULL_STORE_CAPABILITIES, InMemoryStore, RecordingSink
from exporter_ops_world import OpsWorld, documents_prefix, text

from exporter.core.schemas import StoreObject
from exporter.services.layout_marker import (
    LAYOUT_DIRNAME,
    LayoutVerifiedMarker,
    LegacyLayoutState,
    PendingLegacyLayout,
)
from exporter.sinks.base import NotSupported
from exporter.sinks.object_store_sink import ObjectStoreSink
from exporter.stores.base import StoreError

AGENCY = "agency-1"

# The chunk fields the earlier layout wrote: no record (as seen in minikube,
# 2026-12-09, on an export by the build before the change).
_LEGACY_CHUNK_FIELDS = ("chunk_id", "document_id", "ordinal", "span", "text")

_RECORD_FIELDS = ("source_url", "agency_id", "chunk_count", "source")


def _metadata_key(document_id: str) -> str:
    return f"{documents_prefix(document_id)}/metadata.json"


def _json(store: InMemoryStore, key: str) -> dict[str, object]:
    payload = store.get_bytes(key)
    assert payload is not None
    blob = json.loads(payload)
    assert isinstance(blob, dict)
    return blob


def _make_legacy(world: OpsWorld) -> None:
    """Turn what `world` published into the earlier layout: every chunk
    stripped of the record, a metadata.json holding it beside them, and no
    layout marker, as on a destination exported before the change."""
    records: dict[str, dict[str, object]] = {}
    for key in sorted(world.store.objects):
        if "/chunks/" not in key:
            continue
        blob = _json(world.store, key)
        document_id = str(blob["document_id"])
        records.setdefault(
            document_id,
            {k: v for k, v in blob.items() if k not in _LEGACY_CHUNK_FIELDS},
        )
        world.store.put_json(key, {k: blob[k] for k in _LEGACY_CHUNK_FIELDS})
    for document_id, record in records.items():
        world.store.put_json(_metadata_key(document_id), record)
    shutil.rmtree(world.work_dir / LAYOUT_DIRNAME, ignore_errors=True)


def _chunk_keys(world: OpsWorld) -> list[str]:
    return sorted(key for key in world.store.objects if "/chunks/" in key)


def _legacy_keys(world: OpsWorld) -> list[str]:
    return sorted(key for key in world.store.objects if key.endswith("/metadata.json"))


def _without_record(world: OpsWorld) -> list[str]:
    return [
        key
        for key in _chunk_keys(world)
        if not all(name in _json(world.store, key) for name in _RECORD_FIELDS)
    ]


def _marker(world: OpsWorld) -> LayoutVerifiedMarker:
    return LayoutVerifiedMarker(
        world.work_dir, agency_id=AGENCY, sink_id="object_store"
    )


def _state(world: OpsWorld) -> LegacyLayoutState:
    return LegacyLayoutState(world.work_dir, agency_id=AGENCY, sink_id="object_store")


@pytest.fixture
def legacy(tmp_path: Path) -> OpsWorld:
    world = OpsWorld(tmp_path=tmp_path)
    world.publish(("d1", text(30)), ("d2", text(30)))
    _make_legacy(world)
    assert len(_legacy_keys(world)) == 2
    assert _without_record(world) == _chunk_keys(world)
    return world


# --------------------------------------------------------------------------
# The migration
# --------------------------------------------------------------------------


def test_an_unchanged_legacy_destination_is_migrated_by_the_next_run(
    legacy: OpsWorld,
) -> None:
    """Nothing moved in CKB, so Gate 1 would skip this run for good. The
    earlier layout keeps it walking: every chunk gets the record, and no
    metadata.json is left."""
    chunks_before = _chunk_keys(legacy)

    report = legacy.export("run-1")

    assert report.outcome == "success"
    assert report.legacy_layout_republished_count == 2
    assert report.legacy_records_removed_count == 2
    assert report.content_changed_count == 2
    assert _legacy_keys(legacy) == []
    assert _chunk_keys(legacy) == chunks_before
    assert _without_record(legacy) == []


def test_the_run_after_a_migration_verifies_it_and_quiet_ticks_then_list_nothing(
    legacy: OpsWorld,
) -> None:
    """The migrating run writes no marker; the next one lists, finds nothing
    and writes it. From then on a quiet tick costs no listing at all."""
    legacy.export("run-1")
    assert not _marker(legacy).present()

    second = legacy.export("run-2")
    assert second.outcome == "unchanged"
    assert _marker(legacy).present()

    legacy.store.calls.clear()
    third = legacy.export("run-3")
    assert third.outcome == "unchanged"
    assert not [call for call in legacy.store.calls if call[0] == "list"]


def test_a_destination_never_in_the_earlier_layout_is_verified_on_its_first_run(
    tmp_path: Path,
) -> None:
    world = OpsWorld(tmp_path=tmp_path)
    world.publish(("d1", text(30)))

    assert _marker(world).present()
    world.store.calls.clear()
    assert world.export("run-1").outcome == "unchanged"
    assert not [call for call in world.store.calls if call[0] == "list"]


def test_a_republish_that_did_not_land_keeps_its_metadata_json_for_the_next_run(
    legacy: OpsWorld,
) -> None:
    """d2's chunks cannot be written this run, so they still lack the record.
    Its metadata.json is what finds it again: it must stay. d1 migrates."""
    d2_chunks = [key for key in _chunk_keys(legacy) if "/d2/" in key]
    legacy.store.fail_keys.update(d2_chunks)

    first = legacy.export("run-1")

    assert first.outcome == "success"
    assert first.legacy_layout_republished_count == 1
    assert first.legacy_records_removed_count == 1
    assert _legacy_keys(legacy) == [_metadata_key("d2")]

    legacy.store.fail_keys.clear()
    second = legacy.export("run-2")

    assert second.legacy_layout_republished_count == 1
    assert second.legacy_records_removed_count == 1
    assert _legacy_keys(legacy) == []
    assert _without_record(legacy) == []


def test_a_removal_that_fails_is_logged_not_the_runs_failure_and_is_retried(
    legacy: OpsWorld, caplog: pytest.LogCaptureFixture
) -> None:
    legacy.store.fail_delete_keys.update(_legacy_keys(legacy))
    caplog.set_level(logging.INFO)

    first = legacy.export("run-1")

    assert first.outcome == "success"
    assert first.legacy_records_removed_count == 0
    assert _without_record(legacy) == []
    assert len(_legacy_keys(legacy)) == 2
    assert "2 document(s) left for the next run" in caplog.text
    assert not _marker(legacy).present()

    legacy.store.fail_delete_keys.clear()
    second = legacy.export("run-2")

    assert second.outcome == "success"
    assert second.legacy_records_removed_count == 2
    assert _legacy_keys(legacy) == []


class _ListingOutageStore(InMemoryStore):
    """Listing raises while `listing_down` is set, as a store outage does."""

    listing_down = False

    def _list_keys(self, prefix: str) -> Iterator[StoreObject]:
        if self.listing_down:
            raise StoreError("InjectedOutage (HTTP 503)")
        return super()._list_keys(prefix)


def test_a_listing_that_fails_does_not_fail_the_export(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _ListingOutageStore()
    world = OpsWorld(tmp_path=tmp_path, store=store)
    world.publish(("d1", text(30)))
    _make_legacy(world)
    store.listing_down = True
    caplog.set_level(logging.WARNING)

    report = world.export("run-1")

    assert report.outcome == "unchanged"
    assert "could not list the destination for the earlier layout" in caplog.text
    assert not _marker(world).present()

    store.listing_down = False
    assert world.export("run-2").legacy_records_removed_count == 1


def test_a_document_that_cannot_republish_does_not_keep_every_tick_walking(
    legacy: OpsWorld, caplog: pytest.LogCaptureFixture
) -> None:
    """d2 went back to in_review, so it is held, never republished, and keeps
    its metadata.json: removing it would leave d2's record nowhere. Once a
    committed run has tried it, it must not veto Gate 1 on its own, or every
    quiet tick would list the destination and walk CKB for as long as d2
    stays in review. It is reported as waiting, by count and by id."""
    legacy.move("d2", status="in_review")
    caplog.set_level(logging.WARNING)

    first = legacy.export("run-1")

    assert first.outcome == "success"
    assert first.legacy_layout_republished_count == 1
    assert first.legacy_layout_waiting_count == 1
    assert _legacy_keys(legacy) == [_metadata_key("d2")]
    assert "waiting: d2" in caplog.text

    legacy.store.calls.clear()
    listed = legacy.source.listed
    second = legacy.export("run-2")

    assert second.outcome == "unchanged"
    assert second.legacy_layout_waiting_count == 1
    assert legacy.source.listed == listed
    assert not [call for call in legacy.store.calls if call[0] == "list"]
    assert not _marker(legacy).present()

    # d2 leaves review: CKB moves, so the run walks and d2 migrates.
    legacy.move("d2", status="finished", updated_at="2026-10-09T09:00:00Z")
    third = legacy.export("run-3")

    assert third.outcome == "success"
    assert third.legacy_layout_republished_count == 1
    assert third.legacy_records_removed_count == 1
    assert third.legacy_layout_waiting_count == 0
    assert _legacy_keys(legacy) == []
    assert _without_record(legacy) == []

    assert legacy.export("run-4").outcome == "unchanged"
    assert _marker(legacy).present()


def test_a_metadata_json_the_manifest_does_not_account_for_is_removed(
    legacy: OpsWorld,
) -> None:
    """A metadata.json with no published document behind it has nothing to
    republish; it is only a junk search document, so it goes."""
    legacy.store.put_json(_metadata_key("ghost"), {"document_id": "ghost"})

    report = legacy.export("run-1")

    assert report.legacy_records_removed_count == 3
    assert report.legacy_layout_republished_count == 2
    assert _legacy_keys(legacy) == []


def test_a_document_deleted_in_ckb_is_deleted_with_its_metadata_json(
    legacy: OpsWorld,
) -> None:
    legacy.move("d2", is_deleted=True)

    report = legacy.export("run-1")

    assert report.deleted_count == 1
    assert legacy.keys_of("d2") == []
    assert _legacy_keys(legacy) == []
    assert report.legacy_layout_republished_count == 1


# --------------------------------------------------------------------------
# The sink verbs
# --------------------------------------------------------------------------


def _sink(store: InMemoryStore) -> ObjectStoreSink:
    return ObjectStoreSink(
        store=store, prefix="content", agency_id=AGENCY, sink_id="object_store"
    )


def test_only_a_metadata_json_directly_under_a_document_is_legacy() -> None:
    store = InMemoryStore()
    for key in (
        f"{documents_prefix('d1')}/metadata.json",
        f"{documents_prefix('d1')}/chunks/00000.json",
        f"{documents_prefix('d2')}/chunks/metadata.json",
        f"{documents_prefix('d3')}/sub/metadata.json",
        "content/agencies/agency-1/manifest.json",
        "content/agencies/other/documents/d4/metadata.json",
    ):
        store.put_json(key, {})

    assert _sink(store).legacy_record_documents() == frozenset({"d1"})


def test_a_store_that_cannot_list_refuses_rather_than_answer_none() -> None:
    """An empty answer is what the coordinator records as verified, and a
    store that cannot list never looked."""
    store = InMemoryStore(capabilities=replace(FULL_STORE_CAPABILITIES, can_list=False))
    store.put_json(_metadata_key("d1"), {})

    with pytest.raises(NotSupported):
        _sink(store).legacy_record_documents()


def test_an_unreadable_or_foreign_pending_record_is_not_trusted(
    legacy: OpsWorld,
) -> None:
    """The pending record replaces a listing, so one that cannot be read, or
    was written for another sink, must send the run back to listing."""
    state = LegacyLayoutState(legacy.work_dir, agency_id=AGENCY, sink_id="other")
    state.save("run-x", PendingLegacyLayout(frozenset({"d9"}), frozenset({"d9"})))
    assert _state(legacy).load() is None
    _state(legacy).path.write_text("{not json", encoding="utf-8")
    assert _state(legacy).load() is None

    report = legacy.export("run-1")

    assert report.legacy_layout_republished_count == 2
    assert _legacy_keys(legacy) == []


def test_removing_legacy_records_never_touches_a_chunk() -> None:
    store = InMemoryStore()
    chunk = f"{documents_prefix('d1')}/chunks/00000.json"
    store.put_json(chunk, {})
    store.put_json(_metadata_key("d1"), {})

    outcome = _sink(store).remove_legacy_records(["d1", "d2", "d1"])

    assert outcome.deleted == ("d1",)
    assert outcome.missing == ("d2",)
    assert list(store.objects) == [chunk]


def test_a_sink_without_an_earlier_layout_is_left_alone(tmp_path: Path) -> None:
    """A sink whose record is not in its chunks never had the earlier layout.
    RecordingSink keeps its real record in a metadata.json, which a migration
    must never take for a legacy one; it declares no record_in_chunks, so the
    coordinator never asks, and the base verbs find nothing and refuse."""
    sink = RecordingSink()
    assert sink.legacy_record_documents() == frozenset()
    assert sink.remove_legacy_records([]).deleted == ()
    with pytest.raises(NotSupported):
        sink.remove_legacy_records(["d1"])

    world = OpsWorld(tmp_path=tmp_path, sink=sink, store=sink.store)
    world.publish(("d1", text(30)))
    records = [key for key in sink.store.objects if key.endswith("metadata.json")]
    assert records

    report = world.export("run-1")

    assert report.outcome == "unchanged"
    assert report.legacy_records_removed_count == 0
    assert [key for key in sink.store.objects if key.endswith("metadata.json")] == (
        records
    )
    assert not (world.work_dir / LAYOUT_DIRNAME).exists()
