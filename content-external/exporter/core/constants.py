"""Invariant constants.

Pure: no I/O, no network, no destination — so it belongs under core/
alongside the rest of the unit-tested heart.

These are the values an operator must NOT be able to change at runtime.
They are baked into the code, not read from the environment, because they
feed the chunker fingerprint: if any of them could drift independently of
a deliberate code change, the fingerprint would stop being a reliable
signal that "something about how we process documents changed" and a
corpus could end up with mixed geometry with no record of how that
happened. Bump a value here only when you deliberately want every document
to be treated as changed on the next run.
"""

from typing import NamedTuple

# Mixed into make_chunk_id() alongside ID_VERSION, the document id and the
# ordinal, so a chunk id from this service cannot collide with an id
# produced by an unrelated system that happens to hash the same way. Also
# part of chunker_fingerprint(): changing it re-keys every id.
ID_NAMESPACE = "ckb-content-external"

# Bump only to deliberately re-key every chunk id ever produced — e.g. if
# make_chunk_id()'s hashing scheme itself changes. A bump makes every
# existing chunk id look new, and because ID_VERSION is part of
# chunker_fingerprint(), it also marks every document content_changed — so
# the whole corpus is re-published on the new scheme rather than only the
# documents that happened to change.
ID_VERSION = 1

# Bump when chunking.py's algorithm changes in a way that would move chunk
# boundaries for existing documents (separator priority, the Estonian
# ordinal guard, the overlap/termination logic, etc).
CHUNKER_VERSION = 3

# Bump when text_normaliser.py's normalisation rules change (e.g. a new
# zero-width character added to the strip set).
NORMALISER_VERSION = 1


class ChunkProfile(NamedTuple):
    """One named chunk-geometry preset. All four sizes are in characters."""

    target: int
    overlap: int
    min: int
    max: int


# Named presets only — never four independent knobs an operator can set
# separately. Chunk size hinges on who embeds the chunks: azure_native
# assumes the destination does its own vectorisation with a generous
# token budget; compact is for an embedder with a tight token limit, where
# an azure_native-sized Estonian chunk would be silently truncated.
#
# Add a third preset here if neither fits a given llm-module deployment's
# embedder — that is cheap. Exposing the four numbers as separate settings
# is exactly what this table exists to prevent.
CHUNK_PROFILES: dict[str, ChunkProfile] = {
    "azure_native": ChunkProfile(target=1200, overlap=200, min=200, max=2000),
    "compact": ChunkProfile(target=450, overlap=80, min=120, max=700),
}

DEFAULT_CHUNK_PROFILE = "azure_native"

# Blob key templates. The literal layout strings live here as the single
# source of truth; ids.py's key-builder functions are what fill in
# {prefix}/{agency_id}/{document_id}/{ordinal}/{run_id} — no
# destination-specific logic (no sink, no store client) belongs in this
# file. {prefix} is CONTENT_EXTERNAL_PREFIX, supplied by the caller, not
# baked in here — it is deployment config, not an invariant.
#
# A document is its chunks and nothing else: there is no separate metadata
# blob. A blob indexer (Azure AI Search) reads one blob as one search
# document and cannot join two, so every chunk blob carries the document's
# whole record, and a metadata blob beside the chunks would only be indexed
# as a junk document of its own. Chunk 00000 stands in for the record where
# the layout needs one (written first, deleted last, read for chunk_count).
# Keys are addressed by ordinal, not by chunk_id, because ordinal -> id is a
# pure function while id -> ordinal is not — this is what lets the orphan
# sweep list a prefix and drop every ordinal >= the current chunk_count
# without needing a manifest.
#
# NOTHING BUT CHUNK BLOBS UNDER {prefix}/agencies/. The Azure AI Search
# indexer's data source is that whole folder: the agency_id is not known
# until the agency is created in the backoffice, so the data source cannot
# name it. Anything else there is indexed as a junk search document, so the
# manifest lives under {prefix}/_control/, beside the deletion journals.
#
# TEMPORARY. Once the Search resources are created together with the agency,
# the data source can name {prefix}/agencies/{agency_id}/documents/ and the
# manifest can move back. That revert restores the legacy template as
# MANIFEST_BLOB_KEY_TEMPLATE and deletes LEGACY_MANIFEST_BLOB_KEY_TEMPLATE,
# legacy_manifest_key() and ManifestStore's legacy fallback.
MANIFEST_BLOB_KEY_TEMPLATE = "{prefix}/_control/manifests/{agency_id}/manifest.json"
# Where every build before the move wrote the manifest. Read only by
# ManifestStore's migration fallback, which moves it to the key above.
LEGACY_MANIFEST_BLOB_KEY_TEMPLATE = "{prefix}/agencies/{agency_id}/manifest.json"
DOCUMENT_CHUNK_BLOB_KEY_TEMPLATE = (
    "{prefix}/agencies/{agency_id}/documents/{document_id}/chunks/{ordinal:05d}.json"
)
# The largest ordinal {ordinal:05d} can write. Past it the key grows a sixth
# digit and a store listing stops coming back in ordinal order, which the
# orphan sweep relies on. MAX_CHUNKS_PER_DOCUMENT is capped from this.
MAX_CHUNK_ORDINAL = 99_999
PENDING_DELETIONS_BLOB_KEY_TEMPLATE = (
    "{prefix}/_control/deletions/pending-{run_id}.jsonl"
)

# The manifest's two version stamps (Key Design #5). `schema_version` versions
# the per-document entry shape; `manifest_schema_version` versions the
# envelope, and moved to 2 when `sink_id` was added, so a manifest written
# before the two-sink change is a detectable migration rather than a manifest
# with a field silently absent (F17). The manifest store refuses to load any
# other value: an unreadable manifest aborts the agency, never degrades.
MANIFEST_DOCUMENT_SCHEMA_VERSION = 1
MANIFEST_SCHEMA_VERSION = 2

# Rule 1. The scraped tree is /scrapped-data in every container that mounts it
# and uploads/scrapped-data/ in S3. Both end in the same path component, so
# the component is what is forbidden — in CONTENT_WORK_DIR and in every key
# prefix alike.
SCRAPPED_DATA_COMPONENT = "scrapped-data"
