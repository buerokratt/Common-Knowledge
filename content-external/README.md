# Content External Service

Reads CKB's cleaned corpus, chunks it, and publishes it to an external
retrieval destination — an object store (S3-compatible / Azure Blob) or the
llm-module, chosen per deployment. Operating the service is in
[RUNBOOK.md](RUNBOOK.md), and a step-by-step staging deployment is in
[docs/staging-deployment.md](docs/staging-deployment.md).

## ⚠️ Global Classifier safety — read this first

This service shares a database and an S3 bucket with the Global Classifier's
data path: the hourly ZIP job (`trigger_zipping` → Ruuter-internal
`GET /ckb/pipeline/zip`) and the Classifier's download endpoint
`GET /ckb/client/data/import`. Six rules
keep that path intact. Each has a **silent** failure mode if violated — there
is no error, no log line, just a Classifier that quietly goes stale.

| # | Rule | What breaks if violated |
|---|---|---|
| 1 | **Never write anything under `uploads/scrapped-data/`** | Whatever is written there gets zipped into the Classifier's payload on the next hourly run. This service's work directory is a separate volume, never a subdirectory of the scraped tree |
| 2 | **Never write `zipped/`** | Corrupts or races the artifact the Classifier downloads |
| 3 | **Never write any `agency_management.agency` column** — in particular `data_hash`, `zipped_data_url`, `zip_dirty`, `is_zipping` | `data_hash` is the Classifier's change-detection token. Writing it makes the Classifier skip a real change or re-pull unnecessarily |
| 4 | **Never call `agency/update-zip-dirty` or `agency/update-data-hash`** | Same as (3), one indirection away |
| 5 | **Never claim `is_zipping`** | `pipeline/zip.yml` selects on `zip_dirty = TRUE AND is_zipping = FALSE`. An agency held by this service would be skipped by the zip drain, and the Classifier's ZIP would silently go stale. This service owns no flag in the `agency` table |
| 6 | **Read S3 with its own boto3 client, not through file-processing's HTTP API** | file-processing both builds the ZIP and mints the Classifier's presigned URLs. It is squarely in the Classifier's path and must not take extra load from this service |

Any change to this service should be checked against these six rules before
it is checked against anything else.

The `scheduler-gate` workflow runs `tests/test_scheduler_yml.py` on every
change to `DSL/CronManager/` or `DSL/CronManagerScripts/`, so a broken
`scheduler.yml` or any edit to `trigger_zipping`, the Classifier's producer,
fails the PR's `scheduler-gate` check.

## Setup

### Docker (matches how CKB runs it)

```bash
docker compose up content-external
```

Builds from [`Dockerfile`](Dockerfile) using the repo root as build context
(root `pyproject.toml` + `uv.lock`, `content-external/` copied in), the same
pattern as `cleaning/`.

### Local development

```bash
uv sync --frozen --extra content-external --group dev
CONTENT_WORK_DIR=/tmp/content-external-work \
  uv run uvicorn --app-dir content-external exporter.api.app:app --reload --port 8125
```

`CONTENT_WORK_DIR` has no default and the service refuses to start without
it — see the note in the table below.

## Environment variables

| Variable | Required | Description |
|---|---|---|
| `CONTENT_WORK_DIR` | **yes — no default** | Path to this service's own working volume — holds the run lock, the deletion journal, the last-run record and the dead-letter record (`_dead_letter/`). Must never be under a `scrapped-data` tree (rule 1), asserted at startup against both the configured value and its resolved real path. There is deliberately no fallback: one would let a deployment that forgot this variable write to a path that is not the mounted volume and keep running. Compose and the chart both set `/var/lib/content-external` |
| `CKB_RUUTER_INTERNAL` | **yes**, from `constants.ini` (no default in code) | CKB's internal Ruuter, project layer included (`http://ruuter-internal:8089/ckb`). The only way this service reaches CKB's database: the export timer calls `/pipeline/content-export` on each tick and `/pipeline/content-export-status` at startup and every poll ([Schedule](#schedule)), and every read goes through the `content-external/*` flows ([Reading CKB](#reading-ckb-through-ruuter-internal)). Startup refuses without it. Compose and the chart mount `constants.ini` at `/app/constants.ini`; an environment variable of the same name overrides it |
| `CKB_VAULT` | from `constants.ini` (no default in code); required for an Azure destination, an Azure manifest store, `llm_module`, or the indexer trigger | Vault's address, as for cleaning. Startup refuses a configuration that reads Vault without it. Compose sets it from the root `.env`'s `CKB_VAULT_ADDR`, default `http://ckb-vault:8200`: a unique alias of CKB's Vault, because another stack on `bykstack` may also run a `vault` service. Set `CKB_VAULT_ADDR` only to point at a different Vault. Outside compose (e.g. the Helm chart), `constants.ini`'s `http://vault:8200` applies |
| `VAULT_TOKEN_PATH` / `VAULT_SECRET_PATH` | `VAULT_SECRET_PATH` required for an Azure destination or explicit Azure manifest store | Vault Agent sidecar (`vault-agent-content`); one agent token serves both the llm-module credential (`LLM_MODULE_VAULT_SECRET_PATH`) and the Azure credential, each read afresh on every use. `VAULT_SECRET_PATH` has no default; the Azure secret path is `blob/connections/azure_blob/content` |
| `CONTENT_SINK` | no (default `object_store`) | `object_store` \| `llm_module` — resolved once, in one factory, at run start |
| `EXPORT_PAGE_SIZE` | no (default `1000`, `1`–`5000`) | Documents per keyset page. Startup refuses more than 5,000 (`MAX_EXPORT_PAGE_SIZE` in `exporter/services/ckb_ruuter.py`): the `content-external/export-documents` flow buffers at most 8 MB of a page (its `limit:`), and a larger page would fail every run with HTTP 300 (the Ruuter image the chart runs) or 500 (a locally built one). To go higher, raise the flow's `limit:` and that constant together. Enumeration still returns the complete list or fails. The default comes from the 50k comparison of 1,000 / 5,000 / 20,000 in [RUNBOOK.md](RUNBOOK.md#with-pagination--measured-2026-10-21). |
| `CKB_QUERY_TIMEOUT` | no (default `35`, seconds, at least `30`) | Read timeout for the watermark and every document page. Startup refuses less than 30 s: it must exceed the flows' 25 s step `timeout:` (`EXPORT_FLOW_TIMEOUT_SECONDS`), so Ruuter answers first. A timed-out query keeps running in Postgres, so lower `EXPORT_PAGE_SIZE` rather than raising either — see [RUNBOOK.md](RUNBOOK.md#signs-the-ceiling-is-being-hit). For the same reason neither a read timeout nor a Ruuter 500 is retried, while connection errors, 429, 502, 503 and 504 are (F8) |
| `EXPORT_SCHEDULE_INTERVAL_SECONDS` | no (default `3600`, at least `60`) | Seconds between scheduled exports while the chatbot's LLM module toggle is OFF. The first fires as soon as the toggle is seen OFF ([Schedule](#schedule)) |
| `EXPORT_SCHEDULE_POLL_SECONDS` | no (default `300`, at least `60`) | Seconds between reads of the toggle. The longest a switch takes to start or stop exports; each read is one query on the chatbot database ([Schedule](#schedule)) |
| `CKB_S3_CONNECT_TIMEOUT` / `CKB_S3_READ_TIMEOUT` | no (defaults `5` / `60`, seconds, greater than `0`) | Timeouts for each attempt to read from CKB's own bucket. Throttles, 5xx, connection errors and timeouts are retried by botocore's standard mode, up to 3 attempts in all (F8); a read that still fails fails the run, and the next tick is the retry |
| `CHUNK_PROFILE` | required for `llm_module`; optional for `object_store` (default `azure_native`) | Chunk geometry preset: `azure_native` (target 1200 / overlap 200 / min 200 / max 2000 chars) or `compact` (450 / 80 / 120 / 700). Overlap is capped at min − 1 so no chunk can fall wholly inside the one before it, which makes `azure_native`'s effective overlap 199. Pinned per deployment alongside the sink, because whoever embeds the chunks decides what fits: on `llm_module` a chunk over the embedder's token budget is silently truncated. An unknown name is refused at startup. Changing it re-chunks the whole corpus on the next run via the chunker fingerprint — and on `llm_module` re-embeds it, so do it as an announced, operator-driven run. A new preset is a reviewed row in `exporter/core/constants.py`, never four separate settings |
| `CONTENT_EXTERNAL_STORE_BACKEND` | no (default `s3`) | `s3` \| `azure_blob` — backend beneath the `object_store` sink |
| `AZURE_SEARCH_VAULT_SECRET_PATH` | no (default empty: off) | Switches on the [Azure AI Search indexer trigger](#azure-ai-search-indexer). Names the Vault KV v2 secret holding `service_name`, `indexer_name` and `admin_key` (compose and `vault/init.sh`: `content-external/azure_search`), read through `VAULT_TOKEN_PATH` on every trigger. Startup refuses it unless the destination is `object_store` + `azure_blob` |
| `AZURE_SEARCH_ENDPOINT` | from `constants.ini`, which the repo ships **empty** (no default in code either); Helm sets it from `contentExternal.azure.searchEndpoint`; required while `AZURE_SEARCH_VAULT_SECRET_PATH` is set | The search service's address, as a template. On the public cloud set `https://{service_name}.search.windows.net`, braces included: `{service_name}` is filled from the secret. Without the placeholder the value is used as it stands (a sovereign cloud's host, a test double). Must be `https://`: the request carries the admin key, so an `http://` value is refused at startup |
| `AZURE_STORAGE_CONTAINER` | **required** for a run on `object_store` + `azure_blob`, no default | Existing destination container. A run without it refuses, naming the variable. An explicit Azure manifest store instead uses `MANIFEST_STORE_BUCKET` |
| `EXTERNAL_S3_ENDPOINT_URL` / `EXTERNAL_S3_BUCKET_NAME` | for a run on `object_store` + `s3` | The destination: any S3-compatible endpoint (SeaweedFS, MinIO, AWS), chosen by URL alone. Path-style addressing. A configured external endpoint must use HTTPS. Startup rejects invalid URLs, but an empty endpoint still allows `/health` to come up. A run refuses and names every missing variable |
| `EXTERNAL_S3_ACCESS_KEY_ID` / `EXTERNAL_S3_SECRET_ACCESS_KEY` | for a run on `object_store` + `s3` | The destination's **own** credentials. They are passed to boto3 explicitly and never come from its default chain, which would pick up `AWS_*`: those are CKB's read-only keys and are never used to write (rule 6). A blank value is refused rather than defaulted. They need `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject` and `s3:ListBucket` on the destination bucket: every delete first HEADs the key to tell `deleted` from `missing`, and HEAD is authorised as a GET. Without `ListBucket`, a missing key answers 403 and is reported as an error, never as absent. The bucket must not be CKB's own (`S3_BUCKET_NAME` on `S3_ENDPOINT_URL`), and no prefix may contain a `scrapped-data` segment (rule 1). In the chart the credentials come from a Secret (`contentExternal.externalStore.secret`) |
| `EXTERNAL_S3_REGION` | for a run on `object_store` + `s3`, and at startup for an explicit `s3` manifest store; no default | Region to sign with. S3-compatible stores ignore the value, but it must still be set. Compose defaults it in `docker-compose.yml`, the chart in `contentExternal.externalStore.region`; a run without it refuses, naming the variable |
| `EXTERNAL_S3_SUPPORTS_BATCH_DELETE` | no (default `true`) | S3 backend only. Set `false` for a store whose `DeleteObjects` is missing or partial. Deletes then go one key at a time, with the same per-key outcome. Azure Blob always deletes through the Blob Batch API (up to 256 keys per batch) and has no equivalent setting |
| `MANIFEST_STORE_BACKEND` / `MANIFEST_STORE_ENDPOINT_URL` / `MANIFEST_STORE_BUCKET` / `MANIFEST_STORE_PREFIX` | required for `llm_module`; optional for `object_store` (defaults to the sink's own store/prefix) | Where the per-agency manifest is committed. The `llm_module` sink has nowhere to hold it, so these must be set explicitly for that deployment — startup fails otherwise. `MANIFEST_STORE_BACKEND` is `s3` \| `azure_blob` \| `local`, or blank to inherit. An explicit `s3` manifest store authenticates with `EXTERNAL_S3_ACCESS_KEY_ID` / `EXTERNAL_S3_SECRET_ACCESS_KEY` / `EXTERNAL_S3_REGION` (on `llm_module` there is no object-store destination, so those keys are the manifest store's), checked at startup. They are sent to `MANIFEST_STORE_ENDPOINT_URL`, so on an `object_store` deployment with a separate manifest bucket they must be valid on both endpoints. Its bucket must not be CKB's own. An explicit `azure_blob` manifest store requires `MANIFEST_STORE_BUCKET` and `VAULT_SECRET_PATH` at startup; its account URL and credentials come from Vault, ignoring `MANIFEST_STORE_ENDPOINT_URL` and `EXTERNAL_S3_*`. Any `MANIFEST_STORE_*` value set beside an empty backend is ignored, and startup logs a warning naming it |
| `MANIFEST_STORE_ALLOW_LOCAL` | no (default `false`) | Development only. `MANIFEST_STORE_BACKEND=local` puts the manifest on `CONTENT_WORK_DIR` and is refused without this flag — see the warning below |
| `LLM_MODULE_*` (base URL, timeouts, batch caps, auth path) | required for `llm_module` | The llm-module sink's wire contract. `LLM_MODULE_BASE_URL` must be `https://`. `LLM_MODULE_VAULT_SECRET_PATH` names the KV v2 secret holding `{"token": …}` (compose: `content-external/llm_module`), read through `VAULT_TOKEN_PATH` on every operation. Not used by the `object_store` sink |
| `LLM_MODULE_COLLECTION` | required for `llm_module` | L19: the **physical** collection this deployment writes to, in every request path (`/ingest/v1/collections/{collection}/…`). A new one beside the live corpus, never the retrieval alias, and never `contextual_chunks_azure` / `contextual_chunks_aws` (refused at startup). 1–64 of `A-Z a-z 0-9 _ -`. Part of the manifest's sink_id (`llm_module:<collection>`), so changing it against an existing manifest fails the run; a re-bootstrap into another collection also takes a fresh `MANIFEST_STORE_PREFIX`. See [docs/llm-module-cutover.md](docs/llm-module-cutover.md) |
| `LLM_MODULE_PROTECTED_COLLECTIONS` | no (default empty) | Comma-separated names `LLM_MODULE_COLLECTION` may never be, case-insensitive, on top of the built-in `contextual_chunks_azure` and `contextual_chunks_aws`. Put the **retrieval alias** here, and any other live collection on that llm-module: startup refuses them, and so does the sink factory |
| `LLM_MODULE_CHUNK_PROFILE_CONFIRMED` | required for `llm_module` | The `CHUNK_PROFILE` name typed again, once it has been checked against the llm-module embedder's token limit (contract §13 q1). Startup refuses `llm_module` until the two match. Compose and the chart set `CHUNK_PROFILE` for every deployment, so it cannot show the check happened on its own. Never give this a default on a deployment surface |
| `LLM_MODULE_ENABLE_METADATA_MERGE` | no (default `false`) | L25. `true` lets a metadata-only change send the record alone (contract §8). Off, every metadata change is a full re-push and a re-embed, which is always correct. Set it only once the llm-module is confirmed to apply a merge all-or-nothing: a far side that answered a merge without applying it would leave stale metadata that nothing retries |
| `LLM_MODULE_ALLOW_PROPOSED_CONTRACT` | no (default `false`) | Development only, and **not needed now that the contract is agreed** (`AGREED_TERMS.status = "agreed"`, recorded 2026-10-28). It matters only if the agreement is withdrawn and `llm_module` is refused again |
| `STALE_SWEEP_ENABLED` | no (default `false`) | L10. After a committed run that saw the whole corpus and held nothing back, ask the destination to delete what was synced before the run and is not in the committed manifest's keep list. Never changes a run's outcome; reported as `stale_sweep=` (`disabled`, `refused`, `not_supported`, `failed`, `done`) |
| `DRAIN_DELETES_ENABLED` | no (default `false`) | J2. Off, `POST /drain_deletions` only reports what it would retry. Run it that way for one full cycle and read the reports before setting `true`. The CLI's `run_ops drain` deletes unless `--dry-run` |
| `RECONCILE_REPAIR_ENABLED` | no (default `false`) | J5. Off, `POST /reconcile_async` only reports drift. `true` also removes orphaned tail chunks, on a sink that can list. The CLI's `run_ops reconcile` repairs only with `--repair` |
| `EXPORT_CONCURRENCY` | no (default `4`, max `16`) | Documents prepared and published in parallel: across documents, never within one, so a document's record still lands before its chunks. The run uses the lower of this and the sink's declared ceiling (`object_store`: 16; `llm_module`: 2, per the agreed contract), and logs when it is capped. Peak memory is `EXPORT_CONCURRENCY × MAX_DOCUMENT_BYTES × 3` plus overhead, asserted at startup against the container limit. A concurrent run commits the same manifest bytes as a sequential one |
| `SINK_FAILURE_ABORT_THRESHOLD` | no (default `25`) | Consecutive **permanent** upsert failures (a refused credential, a missing bucket, a wrong base URL) after which the run aborts with nothing committed and reports `failed` / `SystemicSinkFailure`. A published document resets the count, and retryable failures never count. One permanent failure is a document's problem: it is held and retried. This many in a row is the destination's |
| `DIFF_ON_MISSING_MANIFEST` | no (default `first_run`) | `first_run` treats a missing manifest as a bootstrap. `fail` refuses it. Flip to `fail` once the bootstrap is done. Even under `first_run`, a first run refuses a destination that already holds the agency's content (see *Running an export*) |
| `BOOTSTRAP_CHECKPOINT_EVERY` | no (default `250`) | On a first run, commit the manifest every N published documents, with the watermark withheld, so a killed bootstrap resumes |

### Azure Blob

The service reads `CONTENT_EXTERNAL_STORE_BACKEND=azure_blob`,
`AZURE_STORAGE_CONTAINER` and `VAULT_SECRET_PATH`. How each deployment sets
them:

- **Compose:** set `CONTENT_EXTERNAL_STORE_BACKEND=azure_blob`,
  `AZURE_STORAGE_CONTAINER` and `COMPOSE_PROFILES=azure-blob` (which starts
  `vault-agent-content`) in the root `.env`. `VAULT_SECRET_PATH` is fixed in
  `docker-compose.yml`.
- **Helm:** set `contentExternal.storeBackend=azure_blob`,
  `contentExternal.azure.container` and `contentExternal.vaultAgent.enabled=true`;
  `contentExternal.azure.vaultSecretPath` defaults to
  `blob/connections/azure_blob/content`. The chart renders the three variables
  from these values and refuses to render if any of them is also set in
  `contentExternal.env` or `extraEnv`, if the container is empty, or if no
  Vault agent is configured.

Step by step: [docs/staging-deployment.md](docs/staging-deployment.md). The
Vault KV v2 secret holds `account_url` plus
exactly one credential form: `account_key`, `sas_token`, or all three of
`tenant_id`, `client_id` and `client_secret` for a service principal. Partial
or mixed forms are refused. Credentials are explicit; no default credential
chain or environment credentials are used. A service principal signs in
against the public-cloud authority (`login.microsoftonline.com`), set in code
so `AZURE_AUTHORITY_HOST` is never consulted; azure-identity may still read
`AZURE_REGIONAL_AUTHORITY_NAME`, which our deployments leave unset. The secret
is read on every store build so rotation is picked up by the next run.

The container must already exist; the exporter never creates it. Credentials
need read, write, delete and list permissions on it: for example a SAS with
`rwdl`, or the Storage Blob Data Contributor role for a service principal.
An explicit Azure manifest store uses `MANIFEST_STORE_BUCKET` with the same
Vault account and credentials. With no explicit manifest backend, it inherits
the destination container and prefix.

Local compose stays on `s3` (SeaweedFS/MinIO) unless `.env` says otherwise.
The Azure backend has run end to end against the Azurite emulator, but not
yet against a real Azure account. Deletes are unverified there: Azurite
rejects Blob Batch requests, and the Azure store always deletes in batches,
so check the first real delete in staging (a refused delete waits in the
drain journal, it is never lost).

### Azure AI Search indexer

The search index over the destination container only catches up once its
indexer runs. With `AZURE_SEARCH_VAULT_SECRET_PATH` set, every run that
changed the container asks Azure to run it (`POST
/indexers/{indexer_name}/run`, answered 202). That covers:

- an export that published, deleted or stale-swept a document;
- a drain that deleted one;
- a purge;
- a `reconcile --repair` that removed an orphaned tail.

A run that changed nothing asks nothing.

How it behaves:

- **Retried on the next run.** Before asking Azure, the run writes
  `{CONTENT_WORK_DIR}/indexer_trigger_pending`, and only a 202 removes it. A
  trigger that failed (Vault or the search service unreachable, a refused
  key) or met an indexer already running (409) stays pending. The next run
  asks again, even an `unchanged` export. An export that failed after
  publishing only marks the need; the next completed run triggers.
- **Never changes a run's outcome.** It runs after the work, still under the
  run lock. The result is the run line's `indexer_trigger=` field, also in
  `last_run.json`, `/health` and each operation's report:

  | Value | Meaning |
  |---|---|
  | `disabled` | `AZURE_SEARCH_VAULT_SECRET_PATH` is not set |
  | `not_needed` | Nothing changed and nothing was pending |
  | `pending` | The run failed; the next completed run triggers |
  | `triggered` | Azure accepted the request |
  | `already_running` | Stays pending; the next run asks again |
  | `failed` | Stays pending; the next run asks again |

- **Read fresh each time.** The secret (`service_name`, the name only, not
  the URL; `indexer_name`; `admin_key`, an **admin** key, since a query key
  cannot run an indexer) is read from Vault on every trigger and never
  cached, so a rotated key is picked up without a restart. The address comes
  from `AZURE_SEARCH_ENDPOINT` in `constants.ini`, which the repo ships empty:
  set it per deployment (Helm: `contentExternal.azure.searchEndpoint`). 429
  and 5xx answers are
  retried briefly, and the key is never logged.

How each deployment switches it on:

- **Compose:** set `AZURE_SEARCH_VAULT_SECRET_PATH=content-external/azure_search`
  in the root `.env`, beside the Azure Blob settings, and replace the
  `REPLACE_ME` placeholders `vault/init.sh` seeded at that path.
- **Helm:** set
  `contentExternal.azure.searchVaultSecretPath=content-external/azure_search`.
  Rendering refuses it on `storeBackend: s3`.

The indexer, its data source (`{CONTENT_EXTERNAL_PREFIX}/agencies/`) and its
index must already exist; this service only runs the indexer. For a deletion
to leave the index too, the data source needs a deletion-detection policy
(native blob soft delete). Without one, a deleted blob's search document
stays even after the indexer runs ([RUNBOOK.md](RUNBOOK.md#azure-ai-search-indexer)).

### Reading CKB's bucket

Set `S3_ENDPOINT_URL`, `S3_BUCKET_NAME`, `AWS_ACCESS_KEY_ID`,
`AWS_SECRET_ACCESS_KEY` and `AWS_REGION` for CKB's own bucket. Compose takes
these from the root `.env`; the chart uses `contentExternal.sourceBucket`,
with the access key and secret supplied through its `secret` reference.
The client is created on the first document read, so enumeration needs no
bucket credentials. Missing endpoint, bucket, credentials or region fail that
read; none has a default in code.

Use a dedicated key with **`s3:GetObject` only**. Enumeration comes from
CKB's database through Ruuter-internal, so no `s3:ListBucket` permission is
needed. Without it, S3 can answer
403 for a missing object; that is indistinguishable from denied access and
therefore fails the run. A definitive object 404 is handled as missing.

These are a different bucket and credentials from `EXTERNAL_S3_*`, which
publishes the output. Reusing file-processing's keys is acceptable for
**local development only**. On Compose that is what happens: content-external
and file-processing read the same `AWS_*` variables from the root `.env`, so a
dedicated key needs a `docker-compose.yml` change. The chart keeps them apart
through `contentExternal.sourceBucket.secret`. The reader always uses its own
boto3 client and never calls file-processing (Global Classifier rule 6).

### The startup validation matrix

Every combination below that is not **OK** fails **at startup**, with a message naming the variable to
set. Not at first commit: a run that discovers a missing manifest store after
publishing 2,000 documents has published them with no record of having done
so, which is indistinguishable from never having run.

| Configuration | Result |
|---|---|
| `object_store`, no `MANIFEST_STORE_*` | **OK** — inherits the sink's own store, bucket and prefix. Zero new configuration for this deployment |
| `llm_module`, no manifest store | **refuses to start** — names `MANIFEST_STORE_BACKEND` |
| `llm_module`, no `LLM_MODULE_BASE_URL`, no `LLM_MODULE_COLLECTION` or no `LLM_MODULE_VAULT_SECRET_PATH` | **refuses to start** — names whichever is missing |
| `llm_module` with `LLM_MODULE_COLLECTION` set to `contextual_chunks_azure`, `contextual_chunks_aws` or a name in `LLM_MODULE_PROTECTED_COLLECTIONS`, or not one plain path segment | **refuses to start** — L19: bootstrap beside, never in place |
| `MANIFEST_STORE_BACKEND=local` without `MANIFEST_STORE_ALLOW_LOCAL=true` | **refuses to start** |
| `MANIFEST_STORE_BACKEND=azure_blob` | **OK** with `MANIFEST_STORE_BUCKET` and `VAULT_SECRET_PATH`; refuses to start if either is missing |
| `llm_module` with no explicit `CHUNK_PROFILE` | **refuses to start** — names `CHUNK_PROFILE`; the default was chosen for a destination that embeds its own chunks |
| `llm_module` with `LLM_MODULE_CHUNK_PROFILE_CONFIRMED` unset or not equal to `CHUNK_PROFILE` | **refuses to start** — names the value it expects |
| `LLM_MODULE_ENABLE_METADATA_MERGE=true` while the contract does not promise a merge | **refuses to start**. Not currently reachable: the agreed contract promises it |
| `llm_module` while the ingest contract is PROPOSED | **refuses to start** — names Open items 5 and 7. **Not currently reachable:** the contract is agreed. It would apply again if the agreement were withdrawn, and `LLM_MODULE_ALLOW_PROPOSED_CONTRACT=true` would then override it for development against the stub only |
| `CHUNK_PROFILE` not a known preset (any sink) | **refuses to start** — lists the valid presets |

One more check is implied by the second row: an explicitly-set manifest store must
be **complete** (`s3` needs a bucket, an endpoint URL and the `EXTERNAL_S3_*`
keys, `azure_blob` needs a container and `VAULT_SECRET_PATH`), or `MANIFEST_STORE_BACKEND=s3` on its own would satisfy the matrix
while naming a store that cannot be addressed.

### Manifest-store inheritance is all-or-nothing

The switch is whether `MANIFEST_STORE_BACKEND` is set.

- **Blank** → the manifest store *is* the object-store sink's own store, and
  the endpoint, bucket **and prefix** are all inherited. The rest of
  `MANIFEST_STORE_*` is ignored in its entirety.
- **Set** → every field comes from `MANIFEST_STORE_*`, and it must be complete.

> **`MANIFEST_STORE_PREFIX=content-manifests` is a recommendation, not an
> always-applied default.** It is the sensible value for an `llm_module`
> deployment, which has to set the backend explicitly anyway. It is *not*
> applied when the store is inherited — if it were, an `object_store`
> deployment that configured nothing would silently relocate its manifest out
> from under `CONTENT_EXTERNAL_PREFIX` and stop being byte-identical to a
> deployment predating the two-sink split.

> **⚠️ `MANIFEST_STORE_BACKEND=local` is for local development only.** The
> danger is not that a filesystem manifest can be lost — it is what being lost
> *looks like*. A re-provisioned volume reads as a **first run**: the entire
> corpus is republished, and every document CKB deleted while the manifest was
> gone is **permanently orphaned**, because it is absent from the database rows
> *and* absent from the manifest, so it can never classify as `deleted`. That
> state must be reachable only by a deliberate act, never by a routine volume
> event — which is why it takes a second flag.

Full validation rules are in `exporter/api/config.py`; the `@model_validator`
methods on `Settings` are the matrix, one per row.

## Observability — how to tell this is working

This is an **hourly job**, and *"the next tick is the retry"* is symmetric: a
wrong base URL, a rotated-away credential or a query past its timeout produce
`failed` every hour, indefinitely, exactly as a transient network blip
produces it once. Two things make the difference visible.

**1. `GET /health` reports the last run.**

```bash
curl -s localhost:8125/health | jq
```

```json
{
  "status": "ok",
  "sink": "object_store",
  "sink_id": "object_store",
  "store_backend": "s3",
  "chunk_profile": "azure_native",
  "work_dir": "/var/lib/content-external",
  "last_run": {
    "outcome": "failed",
    "run_id": "r-2026-09-16T17",
    "agency_id": "…",
    "finished_at": "2026-09-16T17:04:11Z",
    "duration_seconds": 251.4,
    "consecutive_failures": 3,
    "consecutive_busy": 0,
    "error_type": "StoreError",
    "run_observed_full_corpus": false,
    "stale_sweep": "not_run",
    "stale_swept_count": 0,
    "rechunk": null
  }
}
```

`sink_id` is the destination's identity as the manifest records it, and it is
the same value every `content-external run` and `content-external error`
line carries as `sink=`. On `object_store` it equals `sink`. On `llm_module`
it is `llm_module:<LLM_MODULE_COLLECTION>`, which tells you which collection
this deployment writes to at a cutover swap or rollback (L19).

`error_type` is the exception class behind a `failed` run, and only that: this
endpoint is unauthenticated. The sanitised message is in the
`content-external error` log line (below).

`run_observed_full_corpus` is true only for a run that classified every row.
A `--limit` run, an aborted run, and a `busy` or `failed` run reported by the
coordinator report false. It is `null` on a record written before the field
existed, on a `busy` the endpoint itself refused, and on a failure reported
before the coordinator ran.

`stale_sweep` and `stale_swept_count` are the L10 sweep's result, the same
value as the run line's `stale_sweep=`. `not_run` means the sweep is enabled
but the run never reached it (`unchanged`, `failed`, `busy`). `rechunk` is
L18's: `null` when no re-chunk is pending, and `refused` on every tick until
an operator runs one by hand (RUNBOOK). The sweep fields are `null` / `0` on
a failure reported before the coordinator ran. `rechunk` is not: a `busy`
tick or an early failure carries a previous `refused` forward, because
neither looked, and only a run that completes clears it.

`last_run` is `null` until a run completes — an hourly job that has never run
is not the same as one that ran and succeeded.

> **`/health` stays 200 even after a failed run, deliberately.** Both probes
> point at it, so a 503 would restart the pod — which fixes neither a wrong
> base URL nor a rotated credential, and the resulting `CrashLoopBackOff`
> would hide the one log line that says why. **Read `last_run.outcome`, not
> the status code.** A startup refusal (bad config, the A14 lock self-test,
> the A16 memory budget) leaves no listener at all, which the probes *do*
> surface.

The record lives in `{CONTENT_WORK_DIR}/last_run.json` rather than in memory,
because an export runs in a spawned process and the CLI is a different process
again — an in-memory value would read `null` forever in production. It is one
record, overwritten; **history outliving the container is deferred work**, not
this.

**2. One greppable line per terminal outcome.**

```bash
docker logs content-external | grep 'content-external run'
```

```
content-external run agency_id=… dead_lettered=0 deletions_recorded=0 \
  docs_content_changed=4 docs_deleted=1 docs_metadata_changed=0 docs_new=12 \
  docs_skipped=3 docs_unchanged=340 duration_seconds=251.400 error_type=- \
  full_corpus=true outcome=success rechunk=- run_id=r-2026-09-16T17 \
  sink=object_store stale_sweep=disabled upsert_deferred=0 \
  upsert_failed_permanent=1 upsert_failed_retryable=0 upsert_published=15
```

The `upsert_*` fields count every upsert by its outcome. A `success` with
non-zero failures is a run whose failed documents keep their previous
manifest entry and are retried next tick. The report names each one in
`publish_failures`, with its status, or with `rechunk_count_mismatch` for a
document held because re-chunking its unchanged content disagreed with the
published count. `full_corpus` is `run_observed_full_corpus`.

Stable prefix, sorted `key=value` fields, every bucket present even at zero —
so an alert rule is a log query and not a code change, and two runs diff
line-for-line. `failed` lands at `ERROR` and everything else at `INFO`,
including `busy`, which is by design not an error. The startup config echo
follows the same convention under `content-external config`. On the
`object_store` sink, a `WARNING` under the same prefix follows it when the
selected backend's destination variables are empty (`EXTERNAL_S3_*`, or
`AZURE_STORAGE_CONTAINER` / `VAULT_SECRET_PATH`). Startup still succeeds, so
`/health` stays up, but every export, drain and reconcile fails with
`ConfigurationError` until they are set.

A run that fails **before** the export can report itself — a configuration
refusal, the agency check, a factory error — adds one more line, under
`content-external error`, with the exception type and its sanitised message.
It is recorded as a `failed` run too, so `/health` and the alert rule see it.
Nothing is written to CKB: cleaning's `send_error` posts to Ruuter's
`reports/logs/add`, which belongs to a scrape's run report, and this service
is read-only against CKB.

Counts never carry document text: ids, hex hash prefixes, counts and
durations only. On the llm-module sink the body of a failed request *is*
Estonian government document text, so this is a data-protection rule and not
a tidiness one.

### The alert thresholds to agree with ops

| Signal | Threshold |
|---|---|
| `last_run.consecutive_failures` | **≥ 2** — one failure is the design working as intended |
| Time since the last `success` or `unchanged` | **> 6 hours** |
| `last_run.consecutive_busy` rising | The export is taking longer than the cron interval. **Lengthen the interval** — nothing in the design depends on its value |

`consecutive_busy` matters because `busy` is correctly not an error: if runs
start exceeding the hourly interval, every tick reports `busy`, detection
latency stops being bounded by the interval, and genuine contention (a drain
colliding with an export) becomes indistinguishable from normal operation.

> A `busy` outcome deliberately **does not** clear the failure streak. A run
> that did not happen is no evidence that whatever was failing has stopped, so
> a drain colliding with an export cannot mask a real failure streak.

## Running an export

> Both entry points below read CKB through Stage E's document source: the
> enumeration through Ruuter-internal and read-only S3 reads of CKB's bucket.
> A run therefore needs `CKB_RUUTER_INTERNAL` reachable (with the
> `content-external/*` flows deployed) and the `AWS_*` / `S3_*` read keys set,
> as well as a configured destination.

**The production surface is the HTTP endpoint**, which this service's export
timer reaches through CKB's Ruuter ([Schedule](#schedule)):

```bash
curl -s -X POST localhost:8125/export_agency_async \
  -H 'Content-Type: application/json' \
  -d '{"agency_base_id":"…","run_id":"r1"}'
# {"status":"started","agency_base_id":"…","run_id":"r1"}
```

It starts the export in its own process and returns at once. `run_id` is
generated when omitted. The outcome is not in the response: read it from
`/health` or the `content-external run` line. A second export while one is
running reports `busy`. If the export this service started last is still
alive, the response itself says `{"status":"busy",…}` and no process starts,
so a retry storm cannot pile up children; otherwise the run lock in the
child decides, and the `busy` shows up in `/health`. Either way it is
recorded and counted in `consecutive_busy`.
`POST /drain_deletions` and `POST /reconcile_async` start the Stage J
operations the same way; see [Deletion operations](#deletion-operations-stage-j).

**The CLI is an operations tool**: the first end-to-end run, a bootstrap
checked on a slice, a re-export by hand.

```bash
python -m exporter.run_sync --agency-id … [--run-id …] [--force] [--limit N] \
  [--accept-existing-content] [--accept-rechunk] [--output-json PATH|-]
```

The report is JSON on stdout (or the file); logs go to stderr. Exit codes are
`0` for `success`/`unchanged`/`busy`, `1` for `failed`, and `2` for a usage or
configuration error. CLI runs take the same lock and show up in `/health`.

- **`--limit N`** reads at most N documents. It never truncates the
  enumeration, because a row left out would read as deleted. Rows past the cap
  are held (`skipped`, reason `limit_reached`) with their published state
  untouched. **The corpus watermark is withheld**, so the next full run still
  walks every row, with Gate 2 sparing the unchanged ones at zero reads. This
  holds on an incremental run too, not only a bootstrap. Without it,
  `--limit 25` would record the full watermark and the next tick would
  report `unchanged` while every other changed document stayed unpublished.
  The report says `run_observed_full_corpus: false`. The flag is false only
  when the cap actually held a row back: a `--limit` larger than the reads
  the run needed skipped nothing, so it counts as a full run.
- **A sweep that concludes from absence needs a clean full run.** The
  llm-module's `synced_at` sweep checks the run through
  `exporter/services/corpus_guard.py`. It refuses unless the run succeeded,
  `run_observed_full_corpus` is true, and `documents_held_back` is 0. A
  held-back document is one that was not published, had a tail delete left
  unconfirmed, or was skipped by a size guard. It keeps its old state and old
  `synced_at`, so a sweep would delete it as stale. Stage J's tail sweep and
  the purge conclude nothing from absence, so they carry other guards; see
  [Deletion operations](#deletion-operations-stage-j).
- **Gate 1 makes a quiet tick cheap.** When the agency's watermark, live
  document count and chunker fingerprint all match the committed manifest,
  the run ends `unchanged` after one watermark query and one manifest read:
  no enumeration, no S3 reads, no commit. It still walks the rows when a
  deletion journal is unclosed or awaiting its mirror, since only a walking
  run settles those. An `unchanged` run reports
  `run_observed_full_corpus: false` and never drives a sweep.
- **`--force`** bypasses Gate 1 and walks every row. A chunker-geometry
  change never needs it.
- **Stuck documents are dead-lettered.** A document skipped for a fault of its
  own — over `MAX_DOCUMENT_BYTES` or `MAX_CHUNKS_PER_DOCUMENT`, undecodable, a
  sidecar that is missing, too large or does not parse, an uncitable
  `source_url` — never fails the run. It is listed in
  `$CONTENT_WORK_DIR/_dead_letter/<agency_id>.json` with its reason, when it
  was first and last seen, and how many runs in a row found it. The report's
  `dead_lettered_count` and the run line's `dead_lettered=` give the size. It
  leaves the record when a run publishes, deletes or finds it unchanged.
  Rows that are only not ready yet and `--limit` skips are not faults and
  are never listed. Uploaded files are not skipped at all: they have no
  public page, so they are published with `source_url: ""` and their
  sidecar is cleared of the presigned download link. See
  [RUNBOOK.md](RUNBOOK.md#dead-lettered-documents).
- **A first run checkpoints.** With no previous manifest, the manifest is
  committed every `BOOTSTRAP_CHECKPOINT_EVERY` published documents (default
  250), with the watermark withheld. A killed bootstrap then resumes where it
  stopped instead of starting over. An incremental run never checkpoints.
- **A first run refuses a populated destination.** With no manifest, the run
  first checks whether the destination already holds this agency's content.
  On a listable sink it lists; otherwise it reads back the first 25
  enumerated documents. If any content is there, the run fails with
  `NonEmptyDestination` and publishes nothing. In a mature deployment a
  missing manifest means something deleted it, and a cold start would
  republish the corpus **and permanently orphan every document CKB deleted
  while it was gone**. So `DIFF_ON_MISSING_MANIFEST=first_run` cannot do that
  damage even if the flip to `fail` was forgotten. The report's
  `first_run_probe` says how the check came out:
  - `empty`: the check found nothing.
  - `populated`: the check found content, and the run was refused.
  - `resumed`: a bootstrap of this service's own died before its first
    checkpoint.
    - A marker at `{CONTENT_WORK_DIR}/_bootstrap/{agency}.inprogress` exists
      from the first upsert to the first commit, and the log line names the
      run that wrote it.
    - It may exist only while no manifest does. Every run that finds a
      manifest removes it first, and that run **fails** if it cannot.
    - A lost volume loses the marker, which refuses: the safe direction.
  - `overridden`: see the next bullet.
  - `unverifiable`: a sink that can neither list nor read back. The config
    flip is then the only defence.
- **`--accept-existing-content`** lets a first run publish into a populated
  destination anyway: it overwrites what it publishes and keeps the rest. Use
  it only when that content is known to be safe to overwrite.
  - It is CLI only. The HTTP endpoint, and so the cron, can never set it.
  - Such a run never writes a marker and removes any it finds, because the
    destination's content is no longer all this service's own. If it fails,
    the retry needs the flag again.
- **A re-chunk on the llm-module sink needs `--accept-rechunk` (L18).** A
  `CHUNK_PROFILE`, `CHUNKER_VERSION` or `NORMALISER_VERSION` change re-chunks
  every document, and on a sink that re-embeds what it receives that is a
  full corpus re-embed on someone else's service. While any committed
  document is on another geometry, a run without the flag fails
  (`RechunkNotAcknowledged`, `rechunk: refused`) having sent nothing — every
  tick, until an operator runs it by hand. A `--limit` slice does not unlock
  the cron: the rest of the corpus is still pending. CLI only. Procedure:
  [RUNBOOK.md](RUNBOOK.md#changing-chunk-geometry-on-the-llm-module-sink).

**Interrupting a run.** On SIGTERM or Ctrl-C the export stops submitting
documents and waits for the ones already in flight. One stuck S3 call can
take up to about 3 × (5 s connect + 60 s read). A container stop grace period
shorter than that ends in SIGKILL. That is safe: nothing commits before the
end, the lock dies with the process, and every upsert is replayed next tick.

Retries: CKB reads through Ruuter-internal back off with full jitter on
connection errors and 408/429/502/503/504, honouring `Retry-After` up to
120 s. Past that, the call fails and the next tick is the retry. A read
timeout and a Ruuter 500 are never retried: either may be a query still
running in Postgres. S3 calls use botocore's own standard-mode retries,
deliberately not doubled.

### Reading CKB through Ruuter-internal

No service calls Resql directly. content-external's three reads are
Ruuter-internal flows under
[`DSL/Ruuter.internal/ckb/GET/content-external/`](../DSL/Ruuter.internal/ckb/GET/content-external/),
each wrapping one read-only Resql query
([`services/ckb_ruuter.py`](exporter/services/ckb_ruuter.py) is the client):

| Flow | Params | Wraps |
|---|---|---|
| `content-external/agencies` | `page`, `pageSize`, `sorting` | `agency/list_agencies` (the one-agency check) |
| `content-external/export-watermark` | `agencyBaseId` | `agency/get_agency_export_watermark` |
| `content-external/export-documents` | `agencyBaseId`, `afterBaseId`, `pageSize` | `source_file/list_agency_export_documents` |

What a flow answers: the rows (HTTP 200); **400** when a param did not
arrive (the flow's allowlist and the Python have drifted; not retried);
**502** when Resql answered with an error (retried); **500 with no body**
when Resql could not be reached or the step hit its `timeout:` (not retried).
Each flow checks Resql's status itself, because CKB's `httpCodesAllowList`
would otherwise pass a Resql 400/500 through as HTTP 200 with the reason
phrase as the body; the client also refuses such a body as an error.

The document flow sets `limit: 8192` (KB): Ruuter buffers only 256 KB of a
response by default, and a 1,000-row page is about 0.81 MB. It also turns
step logging off, since ruuter-internal otherwise logs every page body.
`tests/test_content_external_flows.py` checks all of this statically, and
that no file under `exporter/` names Resql's address or any host.

In Kubernetes, ruuter-internal's init container clones its DSL from
`buerokratt/Common-Knowledge`, so these flows must be in what it clones
before an exporter image that needs them is deployed.

## Deletion operations (Stage J)

Three operations act on deletions outside an export. Each takes **the same
whole-run lock** as the export, so each reports `busy` and touches nothing
while an export or another operation runs. Each records its outcome in
`$CONTENT_WORK_DIR/last_<operation>.json`, never in the export's
`last_run.json`, so A15's alert is unaffected. `/health` shows `last_drain`
and `last_reconcile`. Each emits one greppable line,
`content-external drain|reconcile|purge k=v …`, with counts and flags only.
Document ids appear only in the JSON report.

```bash
python -m exporter.run_ops drain     --agency-id … [--dry-run]  [--run-id …] [--output-json PATH|-]
python -m exporter.run_ops reconcile --agency-id … [--repair]   [--run-id …] [--output-json PATH|-]
python -m exporter.run_ops purge     --agency-id … --confirm …  [--run-id …] [--output-json PATH|-]
```

Exit codes are as for `run_sync` — `1` for `failed`, `2` for a usage or
configuration error — with one addition: a purge that did not finish
(`busy`, `incomplete`) also exits `1`, so `purge && next_step` never carries
on past it.

**The drain (J1, J2)** retries whole-document deletes that earlier runs
journalled and the destination did not confirm.

- It reads only journals a committed run has closed. Unclosed ones are the
  next export's (`awaiting_export`).
- It never deletes a document the committed manifest lists again
  (`skipped_republished`).
- It leaves tail deletes to the next export, which retries them itself
  (`tails_left_to_export`), and counts reconcile's refused orphan tails
  apart (`tails_left_to_reconcile`): no export retries those, the next
  `reconcile --repair` does.
- It reads the manifest only when a pending delete needs re-checking, so a
  deployment whose first export has not committed reports `nothing_pending`,
  not `failed`. A pending delete with no manifest still fails, rather than
  delete blind.
- It writes its intents and outcomes into the journal it drains, then
  mirrors every closed journal not mirrored at its current length.
- `--dry-run` writes nothing. Its `candidate_ids` are in the CLI's JSON
  report only; the HTTP path logs counts (F13).
- `POST /drain_deletions` is always dry unless `DRAIN_DELETES_ENABLED=true`.
  Its body may ask for `"dry_run": true`, never for a real drain.

**Reconcile (J4, J5, J9)** compares the destination with the committed
manifest. `scope` says how much of the destination it could see:

| `scope` | When | What it can see |
|---|---|---|
| `full` | the sink can list (object store) | every document, including ones the manifest does not know |
| `manifest_documents` | read-back, no listing (llm-module under the agreed contract) | the manifest's documents only; `unrecorded_documents` is not measured. No drift is **`clean_partial`, never `clean`** |
| `none` | neither | nothing. The outcome is **`unverifiable`, never `clean`** |

`clean` is only ever a full-scope result, so an alert keyed on it cannot be
satisfied by a comparison that saw part of the destination.

- Drift is counted per category: `missing_documents`, `record_missing`,
  `chunk_gaps`, `orphan_tail_*`, `unrecorded_documents`.
- `--repair`, or `RECONCILE_REPAIR_ENABLED=true` on `POST /reconcile_async`,
  removes **orphaned tail chunks only**. It does so only at `full` scope, and
  only for a document whose record states its count (on the object-store
  sink, the record is the one every chunk carries, read from chunk `00000`).
  A tail is every ordinal
  at or past the *larger* of that count and the manifest's, so a live chunk
  the manifest has not caught up with is never deleted. A tail the
  destination refuses (`tails_unresolved`) is retried by the next repair,
  from its own listing.
- Every other category stays report-only.

**The purge (J7, J8)** deletes everything the committed manifest records for
the agency. It works by running the diff with no rows and dispatching the
deletes through the sink like any other.

- It has no HTTP route and no setting, and it refuses to start unless
  `--confirm` repeats the agency id.
- A sink with an agency-scoped delete is then asked to remove anything the
  manifest never recorded (`residue`). A listing confirms the destination
  empty (`residual: verified_empty`), and only then is the outcome
  `purged`. Without a listing, `residual` is `unverifiable` and a purge whose
  every delete was acknowledged is `purged_unverified` (J9).
- It commits an empty manifest. Deletes the destination refused stay in the
  journal for the drain.
- **The next export republishes every finished document CKB still holds**,
  so disable the export's schedule first. See
  [RUNBOOK.md](RUNBOOK.md#purging-an-agency-j7-j8).

The drain and reconcile have schedules of their own, shipped disabled like
the export's; see [Schedule](#schedule). Until they are enabled, both
endpoints are called by hand.

**The HTTP endpoints are unauthenticated**, like `POST /export_agency_async`.
Ruuter internal calls them over `bykstack`, and compose also publishes 8125
on the host for development. Once `DRAIN_DELETES_ENABLED=true`, anything
that reaches the port can trigger a real drain, and with
`RECONCILE_REPAIR_ENABLED=true` a tail repair. Neither can delete beyond
what the journal and the listing already justify, and no caller can loosen
either setting, but in any shared environment keep 8125 off every network
except the internal one.

## Schedule

**The hourly export is this service's own timer**
([`exporter/services/export_schedule.py`](exporter/services/export_schedule.py)),
not a CronManager job. It must not fire at all while the chatbot's LLM module
toggle is ON, and CronManager cannot do that: it has no pause or unschedule
endpoint, its `/reload` adds or replaces jobs but never removes one, and on
Kubernetes its job files are re-cloned from git whenever its pod starts.

**CKB only reads the toggle; the chatbot is not changed.** The chatbot calls
nothing when its settings are saved and its database has no trigger, so
nothing tells CKB that the toggle changed. The timer polls it instead:

```
every EXPORT_SCHEDULE_POLL_SECONDS ──► CKB pipeline/content-export-status
                                          │ gate reads llm_module_active
                                          │ from the chatbot's byk database
                          OFF ────────────┴──────────── ON
                           ▼                              ▼
                  timer active                    timer inactive
                  export now, then hourly         nothing fires

every tick ──► CKB pipeline/content-export ──► gate ──► POST /export_agency_async
```

The timer has three states, shown in `/health` as `export_schedule.state`:

| State | When | What fires |
|---|---|---|
| `unknown` | From startup until CKB answers `pipeline/content-export-status` | Nothing. Asked again every 60 s while CKB cannot answer |
| `active` | The toggle is OFF | One export at once, then one every `EXPORT_SCHEDULE_INTERVAL_SECONDS` (default 3600), measured from the last tick CKB answered. A tick CKB does not answer is retried after 30 s, backing off ([below](#a-failed-tick-is-retried)). The toggle is still polled |
| `inactive` | The toggle is ON, or the gate skipped for a settled reason (no domain configured, unknown domain) | No export. Only the toggle poll runs |

What moves it:

- **This service starts.** The timer asks CKB's
  [`pipeline/content-export-status`](../DSL/Ruuter.internal/ckb/GET/pipeline/content-export-status.yml),
  which returns the [gate's](#the-chatbots-llm-module-toggle-gates-all-three-jobs)
  answer and calls nothing back, and settles from it. With the toggle OFF that
  means an export at once, catching up whatever changed while it was down. A
  `toggle_unreadable` answer, or no answer, is asked again a minute later.
- **The poll.** Every `EXPORT_SCHEDULE_POLL_SECONDS` (default 300, at least
  60) the timer asks `content-export-status` again. OFF makes it `active` and
  exports at once; ON, or another settled skip, makes it `inactive`. So a
  toggle switched OFF starts an export within one poll interval, and one
  switched ON stops the timer within one. An unsettled answer
  (`toggle_unreadable`, CKB not answering) keeps the current state, so a brief
  outage never starts or stops exports. Each poll is one gate query on the
  chatbot database; the last one is in `/health` as
  `export_schedule.last_poll_at` and `last_poll_result`. The startup read is
  recorded there too, so a timer stuck in `unknown` shows why
  (`unreachable`, `toggle_unreadable`).
- **A tick finds the toggle ON.** If the toggle went ON after the last poll,
  the tick's gate skips with `llm_module_active` and the timer stops itself.
  That tick exports nothing.
- **Forcing a re-check.** CKB's
  [`pipeline/content-export-sync`](../DSL/Ruuter.internal/ckb/GET/pipeline/content-export-sync.yml)
  reads the toggle now and POSTs `/schedule/start` (run) or `/schedule/stop`
  (skip), without waiting for the next poll. Nothing calls it on a schedule;
  it is for an operator, e.g. right after setting `BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID`.

Each tick calls CKB's
[`pipeline/content-export`](../DSL/Ruuter.internal/ckb/GET/pipeline/content-export.yml)
at `CKB_RUUTER_INTERNAL`, which reads the toggle again and, only while it is OFF,
POSTs `/export_agency_async` back here. The gate stays the one judge of
whether an export runs; the timer only decides when CKB is asked. A tick's
result is in `/health` as `export_schedule.last_tick_result`: `started` or
`busy`, the gate's skip reason, `no_agency` (CKB has no agency yet; waits a
full interval like any settled answer), or a failure, `unreachable` or
`http_<status>`. An export already running when the toggle is switched ON is
not cancelled.

#### A failed tick is retried

A tick CKB does not answer with a 200 is a failure: `last_tick_result` is
`unreachable` when Ruuter did not answer at all, `http_<status>` when it
answered with a failed flow (300 from the chart's image, 500 from a local
build). It is tried again 30 s later, then after 60 s, 120 s and so on, never more than
`EXPORT_SCHEDULE_INTERVAL_SECONDS` apart. The first tick CKB answers resets
this, and the interval is measured from it. Each failed attempt logs a
WARNING with its attempt number, the flow's path and HTTP status, and the
delay before the next; the tick that recovers logs `started after N failed
attempts`. `/health` shows `export_schedule.consecutive_tick_failures` and
`next_tick_at`.

This exists for Kubernetes. The timer's first tick fires about a second after
the pod starts, and the flow's POST back to `/export_agency_async` goes through
this service's own Service, which routes nothing until the readiness probe
passes. Ruuter cannot catch that connection failure inside the flow (an
`error:` step only catches a status code), so the flow fails: HTTP 300 from the
Ruuter image the chart runs, 500 from a locally built one. Without the
retry the first export would wait a full interval; with it, the export starts
within about 30 s of the pod starting. Changing the probes would not help: the
first tick still comes before the pod is ready.

Retrying is safe. Every attempt meets the gate again, so a retry cannot export
while the toggle is ON. If a "failed" tick did start an export, the retry
answers `busy`. Answers CKB did give (`started`, `busy`, a gate skip) are
never retried, and a `/schedule` call made while a tick was in flight is
never undone by that tick's retry.

`POST /schedule/start` cannot cause an export while the toggle is ON: its
tick meets the gate, which skips and stops the timer again, and the next poll
would stop it anyway. A poll answer that was in flight when a `/schedule`
call changed the state is dropped, so it never undoes that call; the next
poll reads the toggle afresh.

**`/schedule/start` and `/schedule/stop` are unauthenticated**, like every
endpoint here, and rely on 8125 being reachable only on the internal network
(see the same note under [Deletion operations](#deletion-operations-stage-j)).
The worst a caller can do is delay
exports: `/schedule/stop` holds them back until the next poll (at most
`EXPORT_SCHEDULE_POLL_SECONDS`), and `/schedule/start` cannot export while
the toggle is ON.

**One process per deployment.** The timer lives in the service process, so
each process polls and ticks on its own. The image runs one uvicorn worker
and the chart one replica; adding `--workers` or replicas would multiply the
polls and the export ticks. Exports would still not overlap — the run lock
refuses a second one as `busy` — but keep it at one.

**Arming a deployment.** With `BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID` empty (the repo default)
the gate skips with `chatbot_domain_not_configured`, so the timer settles
`inactive` and nothing ever fires. content-external logs one WARNING when a
toggle read first sees an unusable domain (`no export will run:
BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID is empty ...`, or `... is not an active
chatbot widget domain` naming the value), again only if that changes, and an
INFO line once it is fixed; never one per poll. Set it only after the
[bootstrap](RUNBOOK.md#first-deployment-bootstrap), then restart
ruuter-internal; on Helm, set `ruuterInternal.chatbotWidgetDomainId` instead,
which renders the line and restarts ruuter-internal. The next poll picks it up; call `pipeline/content-export-sync`
to have it picked up at once. Nothing is configured on the chatbot side:
`resql-users` must reach the chatbot's `byk` database, and that is all.

**When something is down.** Nothing changes state on a failure; the timer
keeps doing what it was doing and asks again:

| Down | Effect |
|---|---|
| CKB's ruuter-internal or the chatbot database, at this service's startup | The timer stays `unknown` and asks again every minute |
| Either, at a poll | `last_poll_result: unreachable` or `toggle_unreadable`; the state is kept and the next poll is the retry |
| CKB's ruuter-internal, at a tick | `last_tick_result: unreachable`, or `http_300` / `http_500` for a failed flow; the tick is retried after 30 s, backing off to the interval ([A failed tick is retried](#a-failed-tick-is-retried)) |

The drain and reconcile are still CronManager jobs, through their own script
and Ruuter step, `pipeline/content-drain` and `pipeline/content-reconcile`, to
`POST /drain_deletions` and `POST /reconcile_async`. Both ship disabled with
`trigger: "false"`; enable each by replacing that value. Both pass the gate,
so neither runs while the toggle is ON, though CronManager still fires them:

| Job | Enabled trigger | Why then |
|---|---|---|
| `trigger_content_drain` | `"0 47 */1 * * ?"` — hourly at :47 | No faster: the journal only has work after an export failed a delete (J3). It may meet a running export's lock and report `busy`; the next hour retries |
| `trigger_content_reconcile` | `"0 35 3 * * ?"` — daily at 03:35 | Off-peak; it takes the same lock as the export (J6) |

Enable them after the export has run, and the drain only after one full cycle
of dry reports ([Draining deferred deletes](RUNBOOK.md#draining-deferred-deletes-j1-j2)).
Enabling a schedule never makes either operation destructive: the drain
deletes only with `DRAIN_DELETES_ENABLED=true`, and reconcile repairs only
with `RECONCILE_REPAIR_ENABLED=true`. The purge is never scheduled (J8).

### The chatbot's LLM module toggle gates all three jobs

The Chatbot settings page has an **LLM module active** toggle (the latest
`public.configuration` row with `key = 'llm_module_active'` for the widget
domain, in the chatbot's `byk` database). It decides
where the bot's knowledge comes from, and therefore whether this pipeline
should run:

- **OFF:** the bot answers through Azure, so CKB exports to Azure Blob: once
  straight away, then hourly ([Schedule](#schedule)).
- **ON:** the bot uses the LLM module, which reads CKB's data itself through
  the hourly ZIP. That path is never gated. The export timer is stopped, and
  the drain and reconcile skip.

Before anything else, each of `pipeline/content-export`, `pipeline/content-drain`,
`pipeline/content-reconcile`, `pipeline/content-export-sync` and
`pipeline/content-export-status` calls the template
[`TEMPLATES/pipeline/content-export-gate.yml`](../DSL/Ruuter.internal/ckb/TEMPLATES/pipeline/content-export-gate.yml).
The template reads the toggle through `resql-users`
([`config/get_domain_configuration`](../DSL/Resql/users/GET/config/get_domain_configuration.sql))
for the one chatbot widget domain named by `BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID` in
[`constants.ini`](../constants.ini). If the gate says skip, the export, drain
and reconcile flows return without calling this service:

| Situation | Decision | `reason` |
|---|---|---|
| `BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID` empty (the repo default) | skip | `chatbot_domain_not_configured` |
| The domain is not an active widget domain (typo, removed) | skip | `chatbot_domain_unknown` |
| `resql-users` answers with an error status | skip | `toggle_unreadable` |
| `resql-users` cannot be reached | the flow fails (HTTP 300 from the Ruuter image the chart runs, 500 from a locally built one); nothing runs | — |
| Latest value for the domain is `'true'` | skip | `llm_module_active` |
| Latest value is `'false'`, or the domain has no row | **run** | `llm_module_inactive` |

No row counts as OFF, as it does in the chatbot's own `message-to-bot.yml`.
Every other uncertain case skips, so a misconfiguration never exports.

A skipped call returns, wrapped by Ruuter as `{"response": …}`,
`{"status":"skipped","run":false,"reason":"…","operation":"export","domain":"…"}`.
Ruuter-internal also logs `content-external export skipped: <reason>`.
A call that runs returns this service's usual `started` or `busy` answer.

Flipping the toggle needs no restart. **ON → OFF:** an export starts at once.
It is an ordinary incremental run against the manifest, so it catches up
everything that changed while the toggle was ON, and the next drain clears
the journals. **OFF → ON:** the timer stops; nothing fires. Azure Blob keeps
the last exported state, and deletion journals stay open.

`python -m exporter.run_sync` and `run_ops` do **not** consult the gate. They
are operator actions.

The gate assumes `CONTENT_SINK=object_store`. With `CONTENT_SINK=llm_module`
([cutover](docs/llm-module-cutover.md)), toggle ON would stop the pushes to
the LLM module, which is the opposite of what that deployment wants. Revisit
the gate before that cutover.

### Why polling

Polling avoids adding a dirty flag and a claim loop like `pipeline/zip.yml`:

- A flag would require editing the five existing endpoints that call
  `agency/update-zip-dirty`: `source/remove`, `source-file/exclude`,
  `source-file/bulk-exclude`, `source-file/remove` and
  `source-file/bulk-remove`.
- It would require a Liquibase migration on a live schema.
- It would naturally reuse or parallel `zip_dirty` / `is_zipping`.
  Claiming `is_zipping` silently stops the Classifier's ZIP from staying
  current (Global Classifier safety rule 5).

A quiet tick while the toggle is OFF costs four queries and one manifest GET:
the gate's toggle read, Ruuter's `list_agencies`, the exporter's
single-agency check and the watermark. That is 96 queries and 24 manifest
GETs per day. While the toggle is ON it costs nothing: no tick fires.
The trade-off is up to one hour to detect a publish, edit or deletion, so
the destination can run an hour behind CKB's GUI and OpenSearch. A document
parked in `in_review` is not published until a curator starts cleaning it
and it finishes; the hourly window is only the polling allowance, not an
end-to-end ceiling. Nothing depends on the interval: if the lag is too long,
shorten it rather than adding a change event.

CKB holds no export state or "last exported" marker. The manifest records
that marker and the published state together in one atomic PUT, after the
corresponding writes have landed. A separate CKB marker could drift after a
failed run, and Global Classifier safety rules 3 and 4 forbid it. There is
no `content_dirty` column, no `update-zip-dirty` call, no claim on `is_zipping`
and no write to any agency column.

## Deployment constraints — never scale this service

The export takes **one whole-run lock** on `CONTENT_WORK_DIR`, and
`drain_deletions` takes the same one. That lock is the only thing preventing a
drain from deleting a key an export has just re-published, and it is an
`flock` — **sound only within one kernel**. The export timer is per process
too: each replica would run its own, and each would tick.

Three facts follow, asserted in three places because one is easy to bypass:

| Fact | Where it is asserted |
|---|---|
| `replicas: 1` | `charts/ckb/templates/content-external-deployment.yaml` |
| `strategy: Recreate` — never `RollingUpdate`, whose whole behaviour is to run two pods at once | same file |
| PVC is `ReadWriteOnce`, on a block or local-backed StorageClass | `values.yaml`, guarded by `ckb.contentExternal.accessMode` in `_helpers.tpl`, which **fails the render** on anything else |

And at startup the service **refuses to start** if it cannot take an exclusive
lock on `CONTENT_WORK_DIR` — so a volume that does not support locking is a
crashed container rather than a concurrency bug found months later.

> **Why `ReadWriteMany` is refused rather than warned about.** On NFS, EFS or
> CephFS, `flock` is advisory and routinely not honoured across nodes: two pods
> would both "acquire" the lock and run concurrent exports **with no error at
> all**. On `ReadWriteOnce` the second pod simply cannot mount — a broken
> deploy rather than corrupted state. RWO is the safe failure; RWX is the
> silent one. The service warns at startup if it detects its work directory on
> a network filesystem, but it cannot reliably detect this, which is why the
> chart guard exists.

In compose, the work directory is a local-driver named volume. Do not run
`docker compose up --scale content-external=N`.

## One agency per deployment, and why it is asserted

CKB enforces one agency per deployment already — agency creation is
existence-checked and returns `409 Conflict`. This service **asserts it
anyway**, because it is the one place where "one agency is N=1, not a special
case" is not true.

The scheduled trigger reads `list_agencies` with `page_size: 1` and
`name asc` and POSTs only that first agency. With two agencies the second is
**never posted**: the first agency's runs keep succeeding, every hour,
forever, with nothing logged as an error. The second agency would simply never
be exported, and nothing would say so. The check below makes every run fail
instead.

The check runs in two places, deliberately asymmetric:

| | More than one agency | CKB unreachable |
|---|---|---|
| **At startup** | **refuses to start**, naming the count | **warns and serves** |
| **At the start of each export** | fails the run, loudly | fails the run |

Startup tolerates an unreachable CKB (Ruuter-internal or the Resql behind
it) because a hard assert there would couple this container's boot to both
being up — which neither compose (this service has no `depends_on`) nor
Kubernetes guarantees — so a transient restart would become a
`CrashLoopBackOff` here. A service that boots and warns
beats one that will not boot. At the start of a run the answer is
load-bearing and the run needs the agency list regardless, so nothing is
tolerated there.

> **If CKB ever supports more than one agency**, the fix is not to relax this
> assertion but to adopt the drain-and-recurse shape
> `DSL/Ruuter.internal/ckb/GET/pipeline/zip.yml` already uses — claim one
> agency at a time rather than fanning out against a shared lock. Note that
> its termination guarantee is a claimed flag on the `agency` row, and **rules
> 3–5 forbid this service writing any `agency` column**, so it would need a
> claim store of its own.

## Which sink is this deployment running?

Check `CONTENT_SINK` in this deployment's environment, or `GET /health`,
which reports the configured sink alongside the last run's outcome. The two
sinks are not equally capable — an operator reading a reconcile report needs
to know that a result like `unverifiable` is a **property of the sink**,
not a fault in this run.

### Sink parity — what each sink can and can't do

| Capability | Object-store sink | llm-module sink | Pipeline behaviour when absent |
|---|---|---|---|
| Per-document upsert | `chunks/NNNNN.json` only, **each carrying the document's whole record** (no separate metadata blob: a blob indexer such as Azure AI Search cannot join two blobs) | one request carrying the record + its chunks | The sink owns batching; the coordinator calls `upsert_document()` either way |
| Deterministic addressing | blob key from `ids.py` | `chunk_id` as the point id — a contract requirement | If the far side re-keys on a content hash instead, idempotency is void |
| `list` | yes | no | Reconcile degrades to manifest-trusted reporting; the orphan sweep uses `synced_at` instead of a listing |
| Batch delete | s3: yes, or per-key with `EXTERNAL_S3_SUPPORTS_BATCH_DELETE=false`; azure_blob: always Blob Batch | batches of up to 500 document ids, one item each; tails by point id | `DeleteOutcome` is identical either way — a missing batch API stays a performance note |
| Stale sweep (`STALE_SWEEP_ENABLED`) | not supported — the ordinal tail rule (Stage J) | `synced_at < run start` **and not in the manifest's keep list** (agreed: §13 q4, q12) | Reported as `stale_sweep=not_supported`; never improvised |
| Agency delete (purge) | prefix delete | by the filterable `agency_id` (agreed: §13 q4, q11) | The purge's residue step reports `not_supported` |
| Re-chunk (a fingerprint change) | a longer run | a full corpus **re-embed** | On the llm-module sink the run is refused until an operator passes `--accept-rechunk` (RUNBOOK) |
| Metadata-only merge | not supported: the record is on every chunk, so a metadata change rewrites every chunk blob (counted as `metadata_full_repush_count`) | the record alone, merged onto every point all-or-nothing (agreed: §13 q3), **only with `LLM_MODULE_ENABLE_METADATA_MERGE=true`** | If unsupported or not enabled, `metadata_changed` degrades to a full re-push and a re-embed. Always reported, never hidden |
| Atomic per document | no — publish write order provides it | when the document fits one request; a larger one is split into ordered parts, **each carrying the full record** | No chunk is ever retrievable before its document's metadata, regardless of sink |
| Holds the manifest | yes | no | Manifest store is configured separately for `llm_module` |
| Read-back for reconcile | via `list` | `GET` per document, listing ordinals (agreed: §13 q13). A `404` counts as "nothing held" only when its body says so | Without it, reconcile reports **"unverifiable"**. With it but no listing, the best result is **"clean_partial"**: `clean` needs a listing |

So: on the `llm_module` sink, `list`-dependent operations (reconcile,
orphan sweep) are expected to report degraded results. That is the sink's
contract, not a bug in this service.

### Destinations in code — two layers

- **`exporter/sinks/base.py` — `ContentSink`.** The coordinator's only
  destination interface: `upsert_document`, `delete_documents`,
  `delete_chunks`, `delete_agency`, `sweep_stale`, `read_document`,
  `holds_agency_content` (the first-run probe, needs `can_list`), plus
  declared `SinkCapabilities`. Those include `max_concurrency`, the sink's own
  ceiling on parallel documents. A sink is bound to one agency when it is
  built. Any capability a sink has not declared raises `NotSupported`; it
  never silently does nothing.
- **`exporter/stores/base.py` — `ExternalStoreClient`.** A key-value view of
  an object store (put / get / exists / list / delete). Only the object-store
  sink and the manifest store use it, never the coordinator.

Two rules an operator reading a report should know:

- **A delete reports per item**: `deleted`, `missing`, `deferred` or
  `failed`. `missing` means "already gone" and counts as success, so a
  replayed delete never fails. `deferred` and `failed` are what the
  deferred-deletion journal keeps.
- **"Absent" and "error" are never confused.** A store read returns nothing
  only when the object definitively does not exist. Every other failure,
  including a 403 that looks like a missing object, is an error, and the run
  fails having committed nothing.

`exporter/sinks/factory.py` is the only place `CONTENT_SINK` is resolved, and
`exporter/stores/factory.py` the only place a store backend is. Each run
builds them; startup does not. `object_store` builds `ObjectStoreSink` over
the selected `s3` or `azure_blob` backend (`exporter/stores/s3_store.py`,
`exporter/stores/azure_blob_store.py`). An explicit manifest store can use
either backend, or `local` for development with
`MANIFEST_STORE_ALLOW_LOCAL=true`. `llm_module` builds `LlmModuleSink` (`exporter/sinks/llm_module_sink.py`
— push, split parts, per-item partial failure, idempotency keys, deletes,
the keep-list sweep, read-back), carrying the run id its Idempotency-Keys
name and a credential read from Vault on every operation (L11). The sink is
selectable because the contract is agreed.

The llm-module wire contract is
[`docs/llm-module-ingest-contract.md`](docs/llm-module-ingest-contract.md),
with its models in `exporter/sinks/llm_module_contract.py`. It is
**agreed — recorded 2026-10-28 on the assumption that the llm-module owner
accepts it as proposed; written sign-off is pending.** What the far side has
promised lives in one constant, `AGREED_TERMS`:
- status `agreed`;
- metadata-only merges (a sidecar change sends the record alone; nothing is
  re-embedded). These stay off per deployment unless
  `LLM_MODULE_ENABLE_METADATA_MERGE=true`, because a far side that
  acknowledged a merge without applying it would fail silently;
- the agency delete;
- the keep-list stale sweep (still off per deployment unless
  `STALE_SWEEP_ENABLED`);
- read-back with ordinals, which the first-run check uses;
- at most 2 documents in parallel.

`PROPOSED_TERMS` keeps the safe values that applied before the agreement:
no merge, no agency delete, no sweep, no read-back, and the sink refused at
startup. If written sign-off differs on any answer, that field goes back to
its `PROPOSED_TERMS` value. Still open, because they are facts rather than
terms: the embedder's token limit (an `llm_module` deployment must set
`CHUNK_PROFILE` and confirm it in `LLM_MODULE_CHUNK_PROFILE_CONFIRMED`), any
enrichment step, and who owns the cutover swap.

**Credential (L11; also Stage H).** One Vault Agent and one role serve both
of content-external's credentials: the llm-module token and the Azure Blob
credential are read with the same agent token at `VAULT_TOKEN_PATH`.
`LLM_MODULE_VAULT_SECRET_PATH` names a KV v2 secret holding
`{"token": "..."}`; `VAULT_SECRET_PATH` names the Azure secret (see
[Azure Blob](#azure-blob)). In compose that agent is `vault-agent-content`,
behind the `llm-module` and `azure-blob` profiles
(`docker compose --profile llm-module up -d`, or `--profile azure-blob`).
`vault/init.sh` creates its role, `content-external-service` with
`content-external-policy`, and a `REPLACE_ME` placeholder at each secret
path, written only where nothing is stored yet:
`content-external/llm_module` — deliberately outside `llm/connections/*`,
which other services' policies can read — and
`blob/connections/azure_blob/content`. A placeholder is refused, never
sent. Write the real secret with `vault kv put`, not `kv patch`: a patch keeps
the placeholder `account_key` beside the new form, and the secret is refused
for holding two. The compose AppRole's `secret_id` expires 24 hours after
`vault-init` mints it and is renewed only when `vault-init` runs again, so
re-run it at least daily
(`docker compose up --force-recreate --no-deps vault-init`); otherwise the
agent cannot re-authenticate and every run reads the credential with an
expired token (`ConfigurationError`, Vault 403). In a cluster, `contentExternal.vaultAgent.enabled: true` runs the same
agent as a sidecar. It authenticates with the pod's service account
(Kubernetes auth, the default, so there is nothing to rotate) or with
AppRole, keeps the token in a memory-backed volume, and points
`VAULT_TOKEN_PATH` at it (Vault's address is `CKB_VAULT` in `constants.ini`). A cluster with the Vault Agent
Injector can use its annotations instead. The Vault-side setup and the
render-time guards are in `charts/ckb/values.yaml`.

**Against the stub, on a laptop (L15).** `tests/llm_module_stub.py` is the
contract as a FastAPI app. The sink refuses `http://`, so serve it over TLS
and trust its certificate:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 7 -subj /CN=localhost \
    -keyout stub.key -out stub.crt
uv run uvicorn --app-dir tests llm_module_stub:app --port 8443 \
    --ssl-keyfile stub.key --ssl-certfile stub.crt
# then, for the exporter:
CONTENT_SINK=llm_module CHUNK_PROFILE=compact \
LLM_MODULE_CHUNK_PROFILE_CONFIRMED=compact \
LLM_MODULE_BASE_URL=https://localhost:8443 LLM_MODULE_COLLECTION=ckb_chunks_v1 \
REQUESTS_CA_BUNDLE=$PWD/stub.crt ...
```

**The cutover (L19–L25)** — bootstrapping beside the llm-module's existing
corpus, the retrieval comparison, the swap and its rollback, and dropping the
old corpus — is planned in
[`docs/llm-module-cutover.md`](docs/llm-module-cutover.md). The hourly ZIP
job is not part of it and keeps running (L24).

The stub serves a well-behaved llm-module; its failure scripting is for the
tests, which run it in-process with no network.

What the object-store sink does and doesn't touch:

- **Every chunk blob is self-describing.** Each `chunks/NNNNN.json` holds the
  document's whole record, flat (`document_id`, `source_base_id`,
  `source_url`, the three hashes, `chunk_count`, `synced_at`, the sidecar
  under `source`), plus `agency_id`, `chunk_id`, `ordinal`, `text` and
  `span`. There is **no `metadata.json`**: a blob indexer reads one blob as
  one search document and cannot join two, so a separate metadata blob would
  only be indexed as a junk document. `chunk_id` is the natural index key.
  A destination exported in the earlier layout (record-less chunks beside a
  `metadata.json`) is migrated by the export itself: it republishes those
  documents and removes the `metadata.json`, then remembers in
  `$CONTENT_WORK_DIR/_layout/` that the destination is clean (RUNBOOK,
  "Migrating an object-store destination to self-describing chunks").
- **Chunk `00000` stands in for the record.** It is written first, so it
  always carries the newest `chunk_count`. On delete, every other object
  under the document goes first, and chunk `00000` only once they are
  confirmed gone. It is kept whenever another delete fails. A document
  with no chunks leaves nothing at the destination.
- **It parses listings and never counts them.** A pseudo-directory entry
  from a gateway is ignored.
- **`delete_agency` removes `documents/` only.** When the manifest store is
  inherited, `_control/` (the manifest and the journal mirrors) shares this
  prefix. It belongs to the manifest store and survives a purge.
- **Only chunk blobs live under `{prefix}/agencies/`.** That folder is the
  Azure AI Search data source, so the manifest is kept at
  `{prefix}/_control/manifests/{agency_id}/manifest.json`, not beside the
  chunks. This is temporary; see RUNBOOK "Manifest location (temporary)".
- **`sweep_stale` is not supported.** On a listable store, orphans are swept
  by the ordinal tail rule; the `synced_at` sweep is for the llm-module sink.

What the llm-module sink does on delete and sweep:

- **Document deletes go in batches, one item per document.** The far side
  deletes a document's points before its record. `404` is "already gone" and
  counts as success; a retryable item is resent alone, and whatever is still
  failing is journalled for a later run.
- **A tail goes as point ids**, rendered from the ordinals the diff hands
  over. The record stays.
- **The sweep carries a keep list.** `STALE_SWEEP_ENABLED=true` (off by
  default) runs it after a committed run that saw the whole corpus and held
  nothing back. It asks the far side to delete what was synced before this
  run started **and** is not among the documents the committed manifest
  lists. An unchanged document is never re-sent, so it keeps an old
  `synced_at` while being live — the keep list is what spares it. A keep
  list is never split and never empty. The outcome is `stale_sweep=` in the
  run line and report; it never changes the run's outcome.

### Does this store work? — the conformance suites

`tests/test_store_conformance.py` asserts the store contract, and
`tests/test_sink_conformance.py` the sink contract. Both always run against
in-memory fakes. Point them at a real S3-compatible endpoint to accept a new
store. The bucket and the keys must exist first. The compose stack's SeaweedFS
is the quickest: it runs with `-s3.config`, so it takes its keys from the root
`.env` and refuses anonymous requests.

```bash
docker compose up -d seaweedfs
docker compose run --rm seaweedfs-init mkdir seaweedfs:conformance   # creates the bucket
export CONFORMANCE_S3_ENDPOINT_URL=http://localhost:8334
export CONFORMANCE_S3_BUCKET=conformance
export CONFORMANCE_S3_ACCESS_KEY_ID=...         # AWS_ACCESS_KEY_ID from the root .env
export CONFORMANCE_S3_SECRET_ACCESS_KEY=...     # AWS_SECRET_ACCESS_KEY from the root .env
uv run pytest tests/test_store_conformance.py tests/test_sink_conformance.py -v
```

Without those variables the live variants skip. `s3-batch` and `s3-per-key`
run the same endpoint with and without `DeleteObjects`. A store is accepted
when every variant passes.
