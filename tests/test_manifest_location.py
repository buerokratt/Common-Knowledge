"""The manifest lives outside `{prefix}/agencies/` (TEMPORARY).

`{prefix}/agencies/` is the Azure AI Search indexer's data source: the
agency_id is not known before the agency is created in the backoffice, so the
data source cannot name it. Anything there that is not a chunk blob is indexed
as a junk search document. These tests run the real coordinator with the
manifest store INHERITED from the destination store (D17) — one container, one
prefix, as an Azure deployment runs — and check what lands under agencies/,
and that a manifest an older build left there is moved out.

Remove with the legacy fallback when the move is reverted.
"""

import re
from pathlib import Path

import pytest
from exporter_ops_world import AGENCY, PREFIX, OpsWorld, text

from exporter.core.ids import legacy_manifest_key, manifest_key
from exporter.core.schemas import Manifest
from exporter.services.manifest_service import ManifestService
from exporter.services.manifest_store import ManifestStore

NEW_KEY = manifest_key(PREFIX, AGENCY)
LEGACY_KEY = legacy_manifest_key(PREFIX, AGENCY)
AGENCIES = f"{PREFIX}/agencies/"
_CHUNK_KEY = re.compile(
    rf"{re.escape(AGENCIES)}{re.escape(AGENCY)}/documents/[^/]+/chunks/[0-9]{{5}}\.json"
)


class InheritedWorld(OpsWorld):
    """OpsWorld with the manifest in the destination store, under its prefix."""

    def manifests(self) -> ManifestService:
        return ManifestService(
            ManifestStore(self.store, prefix=PREFIX),
            sink_id=self.the_sink.sink_id,
            on_missing="first_run",
        )

    def manifest(self) -> Manifest | None:
        return ManifestStore(self.store, prefix=PREFIX).load(AGENCY)


@pytest.fixture
def world(tmp_path: Path) -> InheritedWorld:
    return InheritedWorld(tmp_path)


def _under_agencies(world: OpsWorld) -> list[str]:
    return sorted(key for key in world.store.objects if key.startswith(AGENCIES))


def test_only_chunk_blobs_are_written_under_agencies(world: InheritedWorld) -> None:
    world.publish(("d1", text(12)), ("d2", text(3)))

    keys = _under_agencies(world)
    assert keys, "the publish wrote no chunks"
    assert [key for key in keys if not _CHUNK_KEY.fullmatch(key)] == []
    assert NEW_KEY in world.store.objects
    assert not NEW_KEY.startswith(AGENCIES)


def test_a_legacy_manifest_is_moved_out_on_an_unchanged_run(
    world: InheritedWorld,
) -> None:
    """An older build's layout: manifest beside the chunks. The next run is
    `unchanged` (no commit), so the move must happen on load — and it must not
    read as a first run, which F21 would refuse against these chunks."""
    world.publish(("d1", text(12)))
    raw = world.store.objects.pop(NEW_KEY)
    world.store.objects[LEGACY_KEY] = raw

    report = world.export("run-1")

    assert report.outcome == "unchanged", report
    assert world.store.objects[NEW_KEY].payload == raw.payload
    assert LEGACY_KEY not in world.store.objects
    assert all(_CHUNK_KEY.fullmatch(key) for key in _under_agencies(world))


def test_a_changed_run_after_the_move_commits_to_the_new_key(
    world: InheritedWorld,
) -> None:
    world.publish(("d1", text(12)))
    world.store.objects[LEGACY_KEY] = world.store.objects.pop(NEW_KEY)
    world.move("d1", text(14))

    report = world.export("run-1")

    assert report.outcome == "success", report
    manifest = world.manifest()
    assert manifest is not None
    assert "d1" in manifest.documents
    assert LEGACY_KEY not in world.store.objects
    assert all(_CHUNK_KEY.fullmatch(key) for key in _under_agencies(world))


def test_the_sink_never_counts_or_deletes_a_legacy_manifest(
    world: InheritedWorld,
) -> None:
    """The legacy key is outside documents/, so the sink's listings, sweeps
    and agency-scoped delete do not see it; only the manifest store moves it."""
    world.publish(("d1", text(12)))
    world.store.objects[LEGACY_KEY] = world.store.objects[NEW_KEY]

    listed = list(world.the_sink.list_documents())

    assert [entry.document_id for entry in listed] == ["d1"]
    assert LEGACY_KEY in world.store.objects
