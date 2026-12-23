# Content-external in staging — deployment guide

Every step and setting needed to run the content-external pipeline in staging
with the **object-store sink on Azure Blob**, for both Docker Compose and Helm.
Operating detail lives in [RUNBOOK.md](../RUNBOOK.md) and design detail in
[README.md](../README.md); this guide links to them rather than repeating them.

Upgrading a staging that already runs an earlier build? See
[Upgrading from an earlier build](#upgrading-from-an-earlier-build).

## Contents

- [Overview](#overview)
- [Decisions to make first](#decisions-to-make-first)
- [Blockers to clear before staging](#blockers-to-clear-before-staging)
- [Step 1 — Azure: storage account, container, credential](#step-1--azure-storage-account-container-credential)
- [Step 2 — Vault: the Azure secret and the agent's access](#step-2--vault-the-azure-secret-and-the-agents-access)
- [Step 3 — Read access to CKB's own bucket](#step-3--read-access-to-ckbs-own-bucket)
- [Step 4A — Compose: configure and deploy](#step-4a--compose-configure-and-deploy)
- [Step 4B — Helm: configure and deploy](#step-4b--helm-configure-and-deploy)
- [Step 5 — Verify the deployment](#step-5--verify-the-deployment)
- [Step 6 — First run (bootstrap)](#step-6--first-run-bootstrap)
- [Step 7 — Enable the schedule](#step-7--enable-the-schedule)
- [Step 8 — Day-2 operation and troubleshooting](#step-8--day-2-operation-and-troubleshooting)
- [Upgrading from an earlier build](#upgrading-from-an-earlier-build)
- [Configuration reference](#configuration-reference)
- [Appendix — the llm-module sink instead](#appendix--the-llm-module-sink-instead)
- [Checklist](#checklist)

## Overview

In staging, content-external copies every finished CKB document into an Azure
Blob container as chunked JSON, once an hour. It never writes to CKB: it reads
document rows through CKB's Ruuter-internal (never Resql directly) and the cleaned Markdown from CKB's own S3 bucket,
then writes chunks, per-document metadata and a manifest to Azure.

```mermaid
flowchart LR
    CE -->|poll every 5 min:<br/>GET /pipeline/content-export-status| RI2[Ruuter-internal<br/>gate]
    RI2 -->|resql-users: llm_module_active| CB[(Chatbot byk database)]
    CE -->|timer: at once, then hourly<br/>while the toggle is OFF| RI[Ruuter-internal<br/>GET /pipeline/content-export]
    RI -->|list_agencies| RQ[(Resql / PostgreSQL)]
    RI -->|POST /export_agency_async| CE[content-external]
    CE -->|watermark + document rows:<br/>GET /content-external/export-*| RI3[Ruuter-internal<br/>content-external/*]
    RI3 -->|get_agency_export_watermark,<br/>list_agency_export_documents| RQ
    CE -->|GetObject: cleaned Markdown + metadata| S3[(CKB S3 bucket)]
    CE -->|read secret per run| V[Vault<br/>via vault-agent token]
    CE -->|chunks, metadata, manifest| AZ[(Azure Blob container)]
```

- **Trigger:** content-external's own timer, not CronManager. While the
  chatbot's **LLM module active** toggle is OFF it exports at once, then every
  hour; while it is ON nothing fires. It reads the toggle every 5 minutes
  and starts or stops itself; the chatbot is not changed
  ([Step 7](#step-7--enable-the-schedule)). Each tick calls
  Ruuter-internal `GET /pipeline/content-export`, which reads the toggle,
  finds the agency and calls content-external `POST /export_agency_async`.
- **Unchanged hours are cheap:** each run first compares the agency's latest
  `updated_at` and live document count with the last run. If nothing changed
  it stops with `unchanged` in about 2 s.
- **What lands in Azure:**
  `content/agencies/<agency_id>/documents/<document_id>/chunks/NNNNN.json`
  per document, and nothing else under `content/agencies/`. That folder is the
  AI Search indexer's data source. The manifest sits outside it, at
  `content/_control/manifests/<agency_id>/manifest.json`. Each chunk blob
  carries the document's whole record (`source_url`, `source.page_title`,
  `agency_id`, `chunk_count` and so on) beside its `text`. There is no
  separate `metadata.json`, because an AI Search blob indexer cannot join
  blobs. The manifest lives in the same container, so an empty container
  means a first run.
- **Only finished documents are published.** Rows still scraping, cleaning or
  `in_review` are held back; deleted, excluded and `not_found` rows are removed
  from the destination.
- **Credentials:** the Azure credential is read from Vault on every run, so
  nothing secret sits in `.env` or a values file.

For scale: in local testing, 100 cleaned documents produced about 1,600
objects (about 2 MB), and a first export of 100 took 15–20 s against a fast
store.

## Decisions to make first

Agree these five before touching any configuration; every later step depends
on them.

| Decision | Options | Recommended for staging |
| --- | --- | --- |
| Deployment method | Docker Compose (`docker-compose.yml` + root `.env`) or Helm (`charts/ckb/values.yaml` + `--set` flags in the deploy job) | Whatever staging already runs CKB on. [Step 4A](#step-4a--compose-configure-and-deploy) and [Step 4B](#step-4b--helm-configure-and-deploy) cover each |
| Content sink | `object_store` (files in a bucket or container) or `llm_module` (pushed to the LLM module's API) | `object_store` on Azure Blob. The `llm_module` contract is not signed off yet ([appendix](#appendix--the-llm-module-sink-instead)) |
| Azure credential form | Account key, SAS token, or a service principal (`tenant_id` + `client_id` + `client_secret`) | Service principal with *Storage Blob Data Contributor* on the one container: scoped, and revocable without rotating the account key |
| Chunk profile | A preset in `content-external/exporter/core/constants.py` `CHUNK_PROFILES` | `azure_native`, the current default. Changing it later re-chunks the whole corpus |
| Which Vault | CKB's own Vault (Steps 2.1–2.3), or the platform team's shared central Vault ([Step 2.4](#24-variant--the-shared-central-vault-helm)) | Whichever Vault CKB's other services use in staging. As of 2026-11-28 CKB still runs its own Vault; only the LLM module has moved to the central one |

Use a **new, empty** Azure container dedicated to this pipeline. The service
refuses a container that already holds objects but no manifest
(`NonEmptyDestination`).

## Blockers to clear before staging

A Helm deployment cannot work without the fixes below; a Compose deployment
needs only rows 1, 2 and 4. Rows 5–9 were found by installing the chart in
minikube on 2026-11-04. Rows 6–9 are fixed in the chart for everything
content-external depends on, so on Helm only rows 1–5 and 10 remain to clear.

| # | Blocker | Affects | Fix |
| --- | --- | --- | --- |
| 1 | The current content-external code, DSL and chart (the Ruuter-only reads, the three `content-external/*` flows, the `constants.ini` mount) are not yet in what staging deploys from. Older code reads Resql directly and lacks those flows | Both | Deploy the content-external image, the DSL and the chart from the same release. An image with the Ruuter-only reads against DSL without the `content-external/*` flows fails every run with HTTP 300 or 500 from Ruuter |
| 2 | The database lacks the export index (changelog `20261020120000-add-source-file-export-index`) | Both | Run Liquibase from a checkout that includes this changelog; [Step 5](#step-5--verify-the-deployment) checks it |
| 3 | No content-external image on GHCR: `build-content-external.yml` has not been run in the `buerokratt` repo | Helm | Run the workflow there so `ghcr.io/buerokratt/common-knowledge:content-external-dev-1-1-1` exists |
| 4 | CronManager, Ruuter-internal and Resql must carry the content-export DSL: `DSL/CronManagerScripts/trigger_content_*.sh` (drain, reconcile), `DSL/Ruuter.internal/ckb/GET/pipeline/content-*.yml`, `DSL/Ruuter.internal/ckb/GET/content-external/*.yml` (the three read flows content-external enumerates through; without them every run fails with HTTP 300 or 500 from Ruuter), `DSL/Ruuter.internal/ckb/TEMPLATES/pipeline/content-export-gate.yml`, `DSL/Resql/ckb/GET/agency/get_agency_export_watermark.sql`, `DSL/Resql/ckb/GET/source_file/list_agency_export_documents.sql`, and for `resql-users` `DSL/Resql/users/GET/config/get_domain_configuration.sql` (the toggle read) | Both | Compose mounts them from the checkout. Helm: rows 5 and 10 |
| 5 | The chart's init containers `git clone` their DSL from `https://github.com/buerokratt/Common-Knowledge.git`, and what they clone does not yet carry the content-export DSL or the `content-external/*` read flows | Helm | Merge the changes into what the chart clones, or point the `git clone` in the Ruuter, Ruuter-internal, Resql, DataMapper and CronManager templates at a ref that has them |
| 6 | Ruuter never loaded `constants.ini`: the chart mounted it at `/app/config/constants.ini`, Ruuter reads `/app/constants.ini`. Every `[#CKB_RESQL]` placeholder stayed unresolved (`Failed to resolve '%5B'`) | Helm | **Fixed for ruuter-internal** (`ruuter-internal-deployment.yaml` mounts `/app/constants.ini`). The public `ruuter-deployment.yaml` still mounts `/app/config/`; content-external never calls it, but the GUI's API does, so fix it for CKB as a whole |
| 7 | Resql connected to `database:5432`; the chart's database Service is `<release>-database` | Helm | **Fixed:** `SQLMS_DATASOURCES_0_JDBCURL` is `jdbc:postgresql://{{ .Release.Name }}-database:5432/ckb_db`, rendered through `tpl` in `resql-ckb-deployment.yaml` |
| 8 | The Liquibase job used `liquibase/liquibase:latest` (5.x, no PostgreSQL driver) and an outdated fork of the repo (14 changelogs missing, the export index among them) | Helm | **Fixed:** `liquibase.image.tag: "4.33"`, and `liquibase.repo` / `liquibase.branch` point at `buerokratt/Common-Knowledge` with every changelog |
| 9 | Ruuter had no readiness probe, so Kubernetes reported it available about 10 s before it listened | Helm | **Fixed for ruuter-internal:** a `tcpSocket` readiness probe on its port. The public Ruuter still has none |
| 10 | The chart has no `resql-users`. The gate reads the toggle at `[#CKB_USERS_RESQL]` (`http://resql-users:8087/users`), the same service CKB's login uses, so it must come from the surrounding Bürokratt deployment. That service must be connected to the chatbot's `byk` database and carry `get_domain_configuration.sql`; without it every gate answer is `toggle_unreadable` or an unreachable Ruuter call, and the timer never starts | Helm | Add the file to the DSL that `resql-users` loads, and check `CKB_USERS_RESQL` resolves in the namespace |

Rows 5–9 affect all of CKB on Helm, not only this pipeline (6 and 9 remain
open for the public Ruuter). Running `helm`
from a Windows checkout also breaks `charts/ckb/constants.ini`, a symlink
checked out as a text file; deploy from Linux or CI. Content-external reads
its endpoints from that file too, so the chart refuses such a render
(`charts/ckb/constants.ini has no CKB_RUUTER_INTERNAL=http(s)://... line`)
rather than deploy a pod that would crash-loop.

## Step 1 — Azure: storage account, container, credential

Create the container yourself before the first run; the service never creates
one.

1. **Storage account.** Use an existing account or create one in the public
   Azure cloud. The service-principal path is fixed to the public cloud
   authority, so Azure Government and Azure China are not supported.
2. **Container.** Create a new, private container, for example
   `ckb-content-external-staging`. Its exact name becomes
   `AZURE_STORAGE_CONTAINER`.

   ```bash
   az storage container create --account-name <account> \
     --name ckb-content-external-staging --auth-mode login
   ```

3. **Credential.** Create exactly one of these. The service uploads,
   downloads, lists, reads properties of and deletes blobs (deletes in batches
   of up to 256 through the Blob Batch API).
   - **Service principal (recommended):** an app registration with a client
     secret, granted *Storage Blob Data Contributor* scoped to the container:

     ```bash
     az role assignment create --role "Storage Blob Data Contributor" \
       --assignee <client_id> \
       --scope /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Storage/storageAccounts/<account>/blobServices/default/containers/ckb-content-external-staging
     ```

   - **SAS token:** read, add, create, write, delete and list on the
     container, with an expiry you will rotate before it lapses.
   - **Account key:** works, but grants the whole account; avoid it outside
     short-lived testing.
4. **Network.** The host or cluster running content-external must reach
   `https://<account>.blob.core.windows.net` on port 443. If the account has a
   firewall, allow the staging egress IPs or use a private endpoint.

Keep the account URL and the credential for Step 2. Only the container name
goes into `.env` or a values file.

## Step 2 — Vault: the Azure secret and the agent's access

The Azure credential lives only in Vault, at the KV v2 path
`secret/blob/connections/azure_blob/content`. Every run reads it through a
token that a Vault Agent keeps fresh, so a rotated credential is used at the
next run with no restart.

Steps 2.1–2.3 assume CKB runs its own Vault. If staging uses the platform
team's **shared central Vault** instead, the secret's format (2.1) is the same,
but who writes it, the policy and the login are different: follow
[2.4](#24-variant--the-shared-central-vault-helm) in place of 2.2 and 2.3.

**A root token for CKB's own Vault.** `vault-init` revokes the root token
after the first setup, so make a short-lived one when you need to write a
secret, and revoke it when you are done. Generating one takes three of the
unseal keys (`keys_base64` in `unseal-keys.json` on the `vault-init-data`
volume) or, with auto-unseal, three of the recovery keys you stored away:

```bash
# With config.prod.hcl (TLS) add to each command, after exec:
#   -e VAULT_ADDR=https://ckb-vault:8200 -e VAULT_CACERT=/vault/tls/ca.crt
docker compose exec vault vault operator generate-root -init
#   prints the OTP and the nonce
docker compose exec vault vault operator generate-root -nonce=<nonce> <key>
#   once per key; the third prints the encoded token
docker compose exec vault vault operator generate-root -decode=<encoded token> -otp=<OTP>
#   prints the root token

# When done:
docker compose exec -e VAULT_TOKEN=<root token> vault vault token revoke -self
```

### 2.1 Write the secret

It must hold `account_url` plus exactly one credential form, and no keys from
another form:

| Form | Keys |
| --- | --- |
| Service principal | `account_url`, `tenant_id`, `client_id`, `client_secret` |
| SAS token | `account_url`, `sas_token` |
| Account key | `account_url`, `account_key` |

`account_url` is `https://<account>.blob.core.windows.net` with no query
string; a SAS goes in `sas_token`, never on the URL.

```bash
# <token>: a root token, made as described at the top of Step 2
docker compose exec -e VAULT_TOKEN=<token> vault \
  vault kv put secret/blob/connections/azure_blob/content \
    account_url=https://<account>.blob.core.windows.net \
    tenant_id=<tenant> client_id=<client> client_secret=<secret>
```

Use `kv put`, **not** `kv patch`. `vault/init.sh` seeds the path with
`account_url` and `account_key` set to `REPLACE_ME`; a patch would keep that
placeholder `account_key` beside your new form, and every run would be refused
for holding two forms.

### 2.2 Policy

`content-external-policy` grants read on that path. On Compose,
[`vault/init.sh`](../../vault/init.sh) creates it on the first setup, and
again on any run given a root token (`VAULT_BOOTSTRAP_TOKEN`, see `.env.example`).
On Helm, if the cluster uses a different Vault, create it there with the same
rules (`vault_put_policy "content-external-policy"` in `vault/init.sh`):

```hcl
path "secret/data/content-external/*" { capabilities = ["read"] }
path "secret/data/blob/connections/azure_blob/content" { capabilities = ["read"] }
path "secret/metadata/blob/connections/azure_blob/content" { capabilities = ["read"] }
path "secret/data/encryption/*" { capabilities = ["deny"] }
path "secret/data/llm/*" { capabilities = ["deny"] }
path "auth/token/renew-self" { capabilities = ["update"] }
path "auth/token/lookup-self" { capabilities = ["read"] }
```

Upload it from a file with `vault policy write content-external-policy policy.hcl`.
Piping it through PowerShell adds a byte-order mark, which Vault rejects as
`illegal char` at 1:1.

### 2.3 Agent authentication

- **Compose (AppRole):** `vault-init` writes `content_role_id` and
  `content_secret_id` to the `vault-agent-creds` volume, and
  `vault-agent-content` logs in with them. The `secret_id` expires 24 h after
  it is minted and is renewed only when `vault-init` runs again. **Re-run it
  at least daily**, for example from host cron:

  ```bash
  docker compose up --force-recreate --no-deps vault-init
  ```

  Otherwise, about a day after deployment, every Azure run fails with
  `error_type: ConfigurationError` (Vault answers 403 to the expired token).
- **Helm (Kubernetes auth, recommended):** once per cluster, bind the policy
  to the chart's service account (`content-external` when
  `serviceAccount.create: true`):

  ```bash
  vault auth enable kubernetes
  vault write auth/kubernetes/config \
    kubernetes_host="https://$KUBERNETES_SERVICE_HOST:$KUBERNETES_SERVICE_PORT"
  vault write auth/kubernetes/role/content-external-service \
    bound_service_account_names=content-external \
    bound_service_account_namespaces=<namespace> \
    token_policies=content-external-policy token_ttl=1h token_max_ttl=4h
  ```

  Kubernetes auth needs no rotation. The chart also supports AppRole
  (`vaultAgent.auth.method: approle` plus a Secret holding `role_id` and
  `secret_id`), but then something must rotate that Secret daily.

### 2.4 Variant — the shared central Vault (Helm)

Use this instead of 2.2 and 2.3 when content-external must use the platform
team's shared Vault, the model the LLM module moved to under its issue #777
(`RAG-Module-Internal/docs/VAULT.md`). In that model the platform team owns the
Vault server, its policies and the AppRole credentials. You never hold a root
token, and nothing like `vault/init.sh` runs against it.

**Status.** CKB is not yet part of the central Vault's setup: no AppRole,
Secret or path exists for it. Everything in "Ask the platform team" below is a
prerequisite they own. The chart values below render cleanly (checked with
`helm template` on 2026-11-28) but have not been run against a real central
Vault. Compose cannot test this: it always runs its own Vault.

**Ask the platform team for:**

1. **A path prefix for CKB**, for example `ckb`. The LLM module's is
   `llm-module`. Below, `<prefix>` stands for it. The KV v2 engine must be
   the one mounted at `secret`: content-external has `/v1/secret/data/`
   fixed in code, and a different mount needs a code change.
2. **The Azure secret written** at `secret/<prefix>/blob/connections/azure_blob/content`,
   with the keys from [2.1](#21-write-the-secret), by someone with write
   access. Use `kv put`, as in 2.1. The `docker compose exec vault` command in
   2.1 does not apply; whoever writes it uses their own token and
   `VAULT_ADDR`.
3. **A policy** attached to content-external's role. The exporter only ever
   reads `secret/data/…`; it never lists or reads metadata:

   ```hcl
   path "secret/data/<prefix>/blob/connections/azure_blob/content" { capabilities = ["read"] }
   # Only with the Azure AI Search indexer trigger (2.5):
   path "secret/data/<prefix>/content-external/azure_search" { capabilities = ["read"] }
   # Only for the llm-module sink (appendix):
   path "secret/data/<prefix>/content-external/llm_module" { capabilities = ["read"] }
   ```

   The agent renews its own token, which needs `auth/token/renew-self` and
   `auth/token/lookup-self`. Vault's built-in `default` policy grants both,
   so keep it attached to the role (do not set `token_no_default_policy`),
   or add the two paths to the policy.
4. **An AppRole for content-external**, for example
   `ckb-content-external-service`, with a `secret_id` that does not expire
   (`secret_id_ttl=0`, as central does for the LLM module). An expiring one
   means re-authentication fails once it lapses, with nothing in the chart to
   rotate it.
5. **A Secret in CKB's namespace** holding that role's `role_id` and
   `secret_id`, for example `ckb-content-external-approle`, created by the
   central setup. Note its key names; the chart expects `role_id` and
   `secret_id` unless told otherwise.
6. **Network access** from CKB's namespace to the central Vault (the LLM
   module uses `http://vault-central.central-vault.svc.cluster.local:8200`).
   Both containers in the pod call it: the sidecar to log in, and the
   exporter itself to read the secret. Unlike the LLM module, content-external
   does not send requests through an agent proxy; it reads the agent's token
   file and calls Vault directly. If the platform team allows Vault traffic
   only through an agent's proxy, that needs a code change.

**Then, in the deploy job,** replace the Vault-related flags from
[Step 4B](#step-4b--helm-configure-and-deploy) item 2 with:

```bash
  --set contentExternal.vaultAgent.enabled=true \
  --set contentExternal.vaultAgent.vaultAddr=http://vault-central.central-vault.svc.cluster.local:8200 \
  --set contentExternal.vaultAgent.auth.method=approle \
  --set contentExternal.vaultAgent.auth.approleSecret.name=ckb-content-external-approle \
  --set contentExternal.azure.vaultSecretPath=<prefix>/blob/connections/azure_blob/content \
  --set-json 'contentExternal.extraEnv=[{"name":"CKB_VAULT","value":"http://vault-central.central-vault.svc.cluster.local:8200"}]'
```

- If the Secret's keys are not `role_id` and `secret_id`, add
  `--set contentExternal.vaultAgent.auth.approleSecret.roleIdKey=<key>` and
  `…secretIdKey=<key>`. If central mounts AppRole somewhere other than
  `auth/approle`, set `contentExternal.vaultAgent.auth.mountPath`.
- `serviceAccount.create` is not needed: AppRole does not bind to a service
  account.
- **Set `CKB_VAULT` through `extraEnv`, not `constants.ini`,** unless the
  cleaning service moves to the central Vault at the same time. Both read
  `CKB_VAULT` from the same `constants.ini`, so editing it would move
  cleaning too. Keep this entry in every later `extraEnv` list (Steps 6.6
  and 7), since each `--set-json` replaces the whole list.
- The sidecar's `vaultAddr` and `CKB_VAULT` must be the same Vault. If they
  differ, the agent gets a token from one Vault and the exporter presents it to
  the other, and every run fails with a 403.
- If the pod runs as non-root, set `contentExternal.podSecurityContext.fsGroup`:
  the Secret is mounted 0440 and the token is written 0640.
- For the llm-module sink, also set
  `LLM_MODULE_VAULT_SECRET_PATH=<prefix>/content-external/llm_module` in the
  same `extraEnv` list.
- For the indexer trigger (2.5), set
  `--set contentExternal.azure.searchVaultSecretPath=<prefix>/content-external/azure_search`,
  not an `extraEnv` entry: the chart renders that variable itself and refuses
  a second definition.

**Check it** before Step 5. The agent must have logged in and written a token
(Step 5.3). The secret must also be readable with that token from the exporter
container:

```bash
kubectl -n <namespace> exec deploy/content-external -c content-external -- python -c \
  "import urllib.request as u; t=open('/vault/agent/token').read().strip(); r=u.Request('http://vault-central.central-vault.svc.cluster.local:8200/v1/secret/data/<prefix>/blob/connections/azure_blob/content', headers={'X-Vault-Token': t}); print(u.urlopen(r).status)"
```

`200` means the address, role, policy and path all line up. It prints only the
status, never the secret. A `403` means the policy does not cover the path, or
the token came from a different Vault. A `404` means the policy is in place but
the secret has not been written there. If the pod does not start, describe it
(`kubectl -n <namespace> describe pod -l app=content-external`): a missing
Secret, or one without the expected keys, stops the volume from mounting. If it
starts but the agent writes no token, read the agent's log
(`kubectl -n <namespace> logs deploy/content-external -c vault-agent`). An
AppRole login error such as `invalid role ID` or `invalid secret id` means the
Secret holds another role's credentials, or names a different AppRole mount.

### 2.5 Optional — the Azure AI Search indexer secret

Skip this unless every run that changes the container should also run the
search indexer over it ([README](../README.md#azure-ai-search-indexer)).

**First, in Azure,** create the indexer, its data source and its index.
content-external only runs the indexer and never creates one.

- **Data source folder:** `<CONTENT_EXTERNAL_PREFIX>/agencies/` (for example
  `content/agencies/`), never the container root. See the
  [RUNBOOK](../RUNBOOK.md#manifest-location-temporary).
- **Deletion detection:** give the data source a deletion-detection policy
  (native blob soft delete, switched on for the storage account). Without
  it, a document content-external deletes stays in the index.

**The secret** lives at `secret/content-external/azure_search`, or
`secret/<prefix>/content-external/azure_search` on the central Vault. It
holds three keys:

| Key | Value |
| --- | --- |
| `service_name` | The search service's **name**, for example `ckb-search`, not its URL |
| `indexer_name` | The indexer's name |
| `admin_key` | An **admin** key; a query key cannot run an indexer |

```bash
docker compose exec -e VAULT_TOKEN=<token> vault \
  vault kv put secret/content-external/azure_search \
    service_name=<name> indexer_name=<indexer> admin_key=<admin key>
```

`vault/init.sh` seeds the path with `REPLACE_ME` placeholders, which a
trigger refuses. `content-external-policy` already grants it
(`secret/data/content-external/*`), so on CKB's own Vault there is no policy
change. On the central Vault, ask for the extra path in 2.4 item 3.

**Then give it the search service's address.** The repo ships
`AZURE_SEARCH_ENDPOINT` **empty** in `constants.ini`, so you must set it. On
the public cloud the value is exactly:

```
https://{service_name}.search.windows.net
```

Type `{service_name}` literally, braces included. It is a placeholder that
content-external fills from the secret's `service_name`, so the one value
works for any search service. Only a sovereign cloud or a private endpoint
needs another host. It must be `https://`: the request carries the admin key,
and content-external refuses an `http://` address at startup.

- **Compose:** edit the root `constants.ini`:
  `AZURE_SEARCH_ENDPOINT=https://{service_name}.search.windows.net`.
- **Helm:** `--set 'contentExternal.azure.searchEndpoint=https://{service_name}.search.windows.net'`
  (single quotes, so the shell leaves the braces alone). The chart writes it
  into content-external's own copy of `constants.ini`; nothing else
  restarts.

**Then switch it on:**

- **Compose:** `AZURE_SEARCH_VAULT_SECRET_PATH=content-external/azure_search`
  in the root `.env`.
- **Helm:** `--set contentExternal.azure.searchVaultSecretPath=content-external/azure_search`.
  It needs `storeBackend=azure_blob` and `azure.searchEndpoint`; rendering
  refuses it without either.

Forgetting the address is caught, never silent: Helm refuses to render, and
under Compose content-external refuses to start with `AZURE_SEARCH_ENDPOINT
is empty`. The pod needs egress to `*.search.windows.net`.

**Check it against the real indexer.** Mock tests and minikube cover this
code, but no real search service has run it yet. The next run that changes
something logs `indexer_trigger=triggered`, then
`content-external indexer run_id=<id> indexer=<indexer> outcome=triggered`.
Confirm that Azure started a run at that time, in the portal (Search service
→ Indexers → the indexer → Execution history) or with:

```bash
curl -s -H "api-key: <admin key>" \
  "https://<service_name>.search.windows.net/indexers/<indexer>/status?api-version=2024-07-01" \
  | jq '.lastResult | {status, startTime, itemsProcessed, itemsFailed}'
```

`startTime` should match the run, and `status` should be `success` once it
finishes. If it reports `failed` instead, read the `content-external indexer ...
outcome=failed` line against the
[RUNBOOK's causes](../RUNBOOK.md#azure-ai-search-indexer). A failure never
fails the export.

**A run that changes nothing does not trigger.** It reports
`indexer_trigger=not_needed` and does not call Azure. The container is exactly
as the indexer last saw it, so a run would index nothing, and an hourly call
that does nothing only uses up the service's rate limit. A run that changed
the container but failed before the call is remembered (`pending`). The next
completed run then triggers, even if it changes nothing itself.

## Step 3 — Read access to CKB's own bucket

Content-external reads the cleaned Markdown and its metadata sidecar from
CKB's S3 bucket, the one file-processing writes. It only ever calls
`s3:GetObject`, so give it a key with exactly that on the bucket (plus
`kms:Decrypt` if the bucket uses SSE-KMS):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": "s3:GetObject",
    "Resource": "arn:aws:s3:::<ckb-bucket>/*"
  }]
}
```

- **Helm:** create a dedicated read-only key and put it in its own Secret
  ([Step 4B](#step-4b--helm-configure-and-deploy)). The chart keeps it separate
  from file-processing's keys.
- **Compose:** content-external and file-processing both read
  `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` from the same root `.env`, so
  content-external runs with file-processing's read-write key. It works, but it
  is broader than needed. Separating them needs a `docker-compose.yml` change
  (distinct variable names for content-external); raise it with the team if
  staging policy requires least privilege.

This key only reads CKB's bucket. It is never the Azure credential, which
comes from Vault (Step 2).

## Step 4A — Compose: configure and deploy

On Compose, everything staging-specific goes in the root `.env` on the staging
host; `docker-compose.yml` defaults to S3 and switches to Azure when `.env`
says so. This needs blocker 1 merged.

1. **Update the checkout** to the release carrying the content-external code
   and DSL.
2. **Add to the root `.env`:**

   ```bash
   # content-external on Azure Blob
   CONTENT_EXTERNAL_STORE_BACKEND=azure_blob
   AZURE_STORAGE_CONTAINER=ckb-content-external-staging
   COMPOSE_PROFILES=azure-blob          # starts vault-agent-content

   # CKB's own bucket (already present for file-processing)
   S3_ENDPOINT_URL=https://<ckb-s3-endpoint>
   S3_BUCKET_NAME=<ckb-bucket>
   AWS_ACCESS_KEY_ID=<key>
   AWS_SECRET_ACCESS_KEY=<secret>
   AWS_REGION=<region>
   ```

   Leave `EXTERNAL_S3_*` unset: they configure the S3 destination and are not
   read on Azure. `CONTENT_SINK=object_store`, `CHUNK_PROFILE=azure_native`,
   `CONTENT_WORK_DIR`, `VAULT_TOKEN_PATH` and `VAULT_SECRET_PATH` are fixed in
   `docker-compose.yml`.
3. **Check the endpoints in `constants.ini`.** Content-external has no
   endpoint defaults in code. It reads `CKB_RUUTER_INTERNAL` and `CKB_VAULT`
   from the checkout's `constants.ini`, which `docker-compose.yml` mounts at
   `/app/constants.ini`, and refuses to start if `CKB_RUUTER_INTERNAL` is
   missing (or `CKB_VAULT`, on Azure). If staging's services or Vault have
   different names, change them there; `CKB_RUUTER_INTERNAL` must end in the
   project layer, `/ckb` (`http://ruuter-internal:8089/ckb`). The file is
   read once at startup, so restart content-external after any change.
   Ruuter-internal reads four more of the pipeline's addresses from the same
   file (`CKB_CONTENT_EXTERNAL`, `CKB_RESQL`, `CKB_USERS_RESQL` and the
   toggle's domain). With the optional search indexer trigger, content-external
   also needs `AZURE_SEARCH_ENDPOINT`, which the repo ships empty
   ([2.5](#25-optional--the-azure-ai-search-indexer-secret)). All seven are in
   [Endpoints in constants.ini](#endpoints-in-constantsini).
4. **Apply the migrations** from the same checkout. Set `CKB_DB_PASSWORD` in
   the root `.env` first, then run `./migrate.sh` (Git Bash or WSL on
   Windows).
5. **Start or rebuild.** Content-external is built from the checkout, so no
   registry image is needed:

   ```bash
   docker compose up -d --build content-external
   docker compose up -d vault-init vault-agent-content
   docker compose up -d --no-deps ruuter ruuter-internal data-mapper cron-manager   # apply changed volumes
   docker compose restart ruuter-internal resql-ckb resql-users cron-manager   # pick up the new DSL
   ```

   `restart` keeps a container's existing mounts. Only `up -d` recreates it
   when its `volumes:` in `docker-compose.yml` have changed.

6. **Schedule the AppRole renewal** from [Step 2.3](#23-agent-authentication)
   (a daily `vault-init` re-run).

Optional switches are **not** read from `.env`. `DRAIN_DELETES_ENABLED`,
`RECONCILE_REPAIR_ENABLED` and `STALE_SWEEP_ENABLED` sit commented out in the
`content-external` service of `docker-compose.yml`; turning one on means
uncommenting it. Any other setting from the
[configuration reference](#configuration-reference), such as
`EXPORT_CONCURRENCY` or `DIFF_ON_MISSING_MANIFEST`, is added there as a new
`environment` line.

## Step 4B — Helm: configure and deploy

On Helm there is one values file, [`charts/ckb/values.yaml`](../../charts/ckb/values.yaml),
and it defaults to S3. Staging switches to Azure with `--set` flags in its
deploy job (or the equivalent parameters in its CD tool). Secrets go in
Kubernetes Secrets and Vault, never in values. Clear blockers 3, 5 and 10
first (6–9 are fixed in the chart).

The Azure switch is a set of plain scalar values, so `--set` is safe:

| Value | Staging setting | What it does |
| --- | --- | --- |
| `contentExternal.storeBackend` | `azure_blob` | Renders `CONTENT_EXTERNAL_STORE_BACKEND`; default `s3` |
| `contentExternal.azure.container` | your container | Renders `AZURE_STORAGE_CONTAINER` |
| `contentExternal.azure.vaultSecretPath` | leave the default | Renders `VAULT_SECRET_PATH` (`blob/connections/azure_blob/content`) |
| `contentExternal.vaultAgent.enabled` | `true` | Runs the Vault Agent sidecar; sets `VAULT_TOKEN_PATH` (the exporter reads Vault's address as `CKB_VAULT` from `constants.ini`) |
| `contentExternal.vaultAgent.vaultAddr` | your Vault URL | The sidecar's own address only. Default `http://vault:8200`. It does **not** set the exporter's `CKB_VAULT`; set that to the same URL (item 3 below) |
| `contentExternal.serviceAccount.create` | `true` | Creates the `content-external` service account that Step 2.3 binds |
| `contentExternal.sourceBucket.*` | CKB's bucket | Endpoint, bucket, region and the Secret holding the read key |
| `contentExternal.extraEnv` | as needed | Extra settings appended to `env`, such as `DIFF_ON_MISSING_MANIFEST` |
| `contentExternal.azure.searchVaultSecretPath` | optional: `content-external/azure_search` | Switches the search indexer trigger on ([2.5](#25-optional--the-azure-ai-search-indexer-secret)); renders `AZURE_SEARCH_VAULT_SECRET_PATH`. Default empty (off) |
| `contentExternal.azure.searchEndpoint` | with the trigger: `https://{service_name}.search.windows.net` | Written into content-external's `constants.ini` as `AZURE_SEARCH_ENDPOINT`, which the repo ships empty. Quote the `--set` (single quotes) so the shell keeps the braces |

The chart refuses to render `azure_blob` without a container, without a Vault
agent, or with any of the rendered names also set in `env` or `extraEnv`. It
also refuses the search trigger without `azure_blob` or without an `https://`
`searchEndpoint`. So a mistake fails the deploy rather than the first run.

1. **Create the source-bucket Secret** (the read-only key from Step 3):

   ```bash
   kubectl -n <namespace> create secret generic ckb-source-readonly \
     --from-literal=access_key_id=<key> \
     --from-literal=secret_access_key=<secret>
   ```

2. **Put the staging flags in the deploy job:**

   ```bash
   helm upgrade --install ckb charts/ckb -n <namespace> \
     --set contentExternal.storeBackend=azure_blob \
     --set contentExternal.azure.container=ckb-content-external-staging \
     --set contentExternal.vaultAgent.enabled=true \
     --set contentExternal.vaultAgent.vaultAddr=https://<staging-vault>:8200 \
     --set contentExternal.serviceAccount.create=true \
     --set contentExternal.sourceBucket.endpointUrl=https://<ckb-s3-endpoint> \
     --set contentExternal.sourceBucket.bucket=<ckb-bucket> \
     --set contentExternal.sourceBucket.region=<region> \
     --set contentExternal.sourceBucket.secret.name=ckb-source-readonly
   ```

   - The chart has no default passwords, and `helm template`/`upgrade`
     fails until each is given. Give the values from the deploy job's
     secret store (never a values file in git) with `--set-string`, not
     `--set`, which reads a digits-only value as a number (`0123` becomes
     `123`). Or set `create=false` and name Secrets that already exist in
     the namespace:

     | Value | Or an existing Secret |
     |---|---|
     | `database.secret.keys.POSTGRES_PASSWORD` | `database.secret.create=false`, `database.secret.existingSecret=<name>` (key `password`) |
     | `timPostgresql.secret.keys.POSTGRES_PASSWORD` | `timPostgresql.secret.create=false`, `timPostgresql.secret.name=<name>` (key `POSTGRES_PASSWORD`) |
     | `tim.config.jwt_keystore_password` (6+ characters), `tim.config.oauth2_client_secret` | `tim.secret.create=false`, `tim.secret.name=<name>` (keys `jwt_integration_key_store_password`, `oauth2_client_secret`) |
     | `rabbitmq.auth.password` (letters and digits only; user `rabbitmq.auth.username`, default `ckb`) | `rabbitmq.auth.create=false`, `rabbitmq.auth.existingSecret=<name>` (keys `username`, `password`) |
     | `opensearch.security.adminPassword`, `opensearch.security.searchServicePassword` | `opensearch.security.existingSecret=<name>` (keys `admin-password`, `search-service-password`) |
     | Optional: `ruuterInternal.centops.apiKey`, `ruuterInternal.centops.apiSecret` (with `centops.url`, `centops.clientId`) | `ruuterInternal.centops.existingSecret=<name>` (keys `api_key`, `api_secret`) |

     A value with a backslash must come from a values file or an existing
     Secret: `--set-string` drops backslashes.

     ruuter-internal reads the CentOps key and secret only at start, and a
     changed key does not restart it: after changing either, run
     `kubectl -n <namespace> rollout restart deploy/ruuter-internal`.

   - Postgres keeps the password it was first created with. On a release
     whose databases already exist, give their current passwords first,
     then change them with `ALTER USER ... PASSWORD` in the database and
     in the Secret together.
   - TIM's Postgres was created with `trust` auth, which is written into
     `pg_hba.conf` on its volume. Removing it from the chart does not
     change existing data: it still accepts any password. Once, on an
     existing release:

     ```bash
     POD=$(kubectl -n <namespace> get pod -l app=tim-postgresql -o name)
     kubectl -n <namespace> exec $POD -- sh -c '
       sed -i "s/^\(host.*\)trust$/\1scram-sha-256/" "$PGDATA/pg_hba.conf"
       psql -U tim -d tim -c "SET password_encryption = '"'"'scram-sha-256'"'"'" \
         -c "ALTER USER tim PASSWORD '"'"'<the TIM_DB password>'"'"'"
       psql -U tim -d tim -c "SELECT pg_reload_conf()"'
     ```

     Leave `local ... trust` lines as they are: they only allow logins
     from inside the container.
   - OpenSearch now runs with its security plugin: HTTPS and a login for
     every request. On the first start with this chart it sets security up
     by itself, also on existing data. The chart makes its CA and
     certificates once (`<release>-opensearch-tls`) and keeps them; or give
     your own with `opensearch.tls.existingSecret`. Set it when deploying
     with Argo CD: it renders without access to the cluster, so the chart
     cannot see its existing certificates and would make new ones on every
     sync. search-service needs an
     image built from this version: older images send no login, and every
     search fails with 401.
   - OpenSearch reads its users only when it first sets security up, so a
     changed password Secret alone changes nothing. Change the password in
     OpenSearch first, then in the Secret, then restart search-service:

     ```bash
     kubectl -n <namespace> exec deploy/opensearch-node -- curl -s \
       --cacert config/certs/ca.crt -u 'admin:<admin password>' \
       -X PUT -H 'Content-Type: application/json' \
       https://localhost:9200/_plugins/_security/api/internalusers/search-service \
       -d '{"password":"<new password>"}'
     ```

     The same call with `internalusers/admin` (and `"backend_roles":[]`)
     changes admin's. If the admin password is lost: the admin certificate
     is not mounted in the pod, and it overrides every security setting, so
     handle it in a private temporary directory:

     ```bash
     D=$(umask 077 && mktemp -d) && cd "$D"
     kubectl -n <namespace> get secret <release>-opensearch-tls -o jsonpath='{.data.admin\.crt}' | base64 -d > admin.crt
     kubectl -n <namespace> get secret <release>-opensearch-tls -o jsonpath='{.data.admin\.key}' | base64 -d \
       | openssl pkcs8 -topk8 -nocrypt -out admin-pkcs8.key
     POD=$(kubectl -n <namespace> get pod -l app=opensearch-node -o name | cut -d/ -f2)
     kubectl -n <namespace> cp admin.crt "$POD:/tmp/admin.crt"
     kubectl -n <namespace> cp admin-pkcs8.key "$POD:/tmp/admin-pkcs8.key"
     ```

     In the pod, load a new `internal_users.yml` with
     `plugins/opensearch-security/tools/securityadmin.sh -f <file> -t internalusers -icl -nhnv -cacert config/certs/ca.crt -cert /tmp/admin.crt -key /tmp/admin-pkcs8.key`.
     Then delete the two files from the pod's `/tmp` and the local
     directory (`cd - && rm -r "$D"`).

   - Never `--set` an item of `contentExternal.env`: Helm replaces the whole
     list, silently dropping `CONTENT_SINK` and `CHUNK_PROFILE`. Use
     `extraEnv`, which is empty by default:
     `--set-json 'contentExternal.extraEnv=[{"name":"DIFF_ON_MISSING_MANIFEST","value":"fail"}]'`.
     A later `--set-json` of `extraEnv` replaces the earlier one, so pass every
     entry each time.
   - Do not set `VAULT_TOKEN_PATH`,
     `CONTENT_EXTERNAL_STORE_BACKEND`, `AZURE_STORAGE_CONTAINER` or
     `VAULT_SECRET_PATH` in `env` or `extraEnv`; the chart renders them and
     refuses duplicates.
   - Leave `externalStore` empty; it is the S3 destination and is not read on
     Azure.
3. **Point the endpoints at staging.** Content-external reads
   `CKB_RUUTER_INTERNAL` and `CKB_VAULT` from the chart's copy of
   `constants.ini` (`charts/ckb/constants.ini`, a link to the repo root's),
   which `content-external-configmap.yaml` mounts at `/app/constants.ini`.
   **`contentExternal.vaultAgent.vaultAddr` does not set `CKB_VAULT`**: it is
   only the sidecar's own address. Left as it is, the sidecar logs in to
   staging's Vault while the exporter reads the Azure secret from
   `http://vault:8200`, and every run fails. Do one of these:
   - **Edit `constants.ini`** in the checkout the deploy job renders from
     (recommended when content-external uses the same Vault as cleaning,
     since the same file gives cleaning its `CKB_VAULT`; for the central
     Vault, see [2.4](#24-variant--the-shared-central-vault-helm)). Set
     `CKB_VAULT` to the same URL as `vaultAgent.vaultAddr`, and
     `CKB_RUUTER_INTERNAL` if Ruuter-internal is not `ruuter-internal:8089`
     in the namespace. It must end in `/ckb`. A change restarts the pod (a
     `checksum/constants` annotation).
   - **Override it in `extraEnv`**, since an environment variable takes
     precedence over the file:
     `--set-json 'contentExternal.extraEnv=[{"name":"CKB_VAULT","value":"https://<staging-vault>:8200"}]'`.
     The `extraEnv` examples in Steps 6 and 7 list only their own entries;
     since each `--set-json` replaces the whole list, add this entry to every
     one of them.

   Ruuter-internal's addresses for content-external and the two Resql
   services come from the same file and have no `extraEnv` override; check
   them against the namespace in
   [Endpoints in constants.ini](#endpoints-in-constantsini).
4. **Check storage.** The work PVC (`content-external-work-pvc`, 1 Gi) uses
   the cluster's default StorageClass and must be `ReadWriteOnce` on block or
   local storage, never NFS, EFS or CephFS: the run lock is an `flock`. The
   chart refuses any other access mode.
5. **Check resources.** The default limit is 1 Gi of memory, which fits the
   default `EXPORT_CONCURRENCY=4`. The service refuses to start if
   concurrency × `MAX_DOCUMENT_BYTES` × 3 + about 192 Mi exceeds the limit, so
   raise both together.
6. **Check the image.** `contentExternal.image.tag` is
   `content-external-dev-1-1-1`; it must exist on
   `ghcr.io/buerokratt/common-knowledge` (blocker 3), built from the same
   release as the DSL and chart (blocker 1).
7. **Deploy** with the command from item 2, from a Linux machine or CI.

The deployment runs one replica with the `Recreate` strategy by design. Never
scale it: two pods would run two exports at once.

## Step 5 — Verify the deployment

Run these before any export. `/health` confirms the configuration, not access
to Azure; the first sample run in Step 6 proves that.

1. **Health.** It must show the Azure backend. The image has no `curl`, so
   use Python:

   ```bash
   # Compose
   docker compose exec content-external python -c \
     "import urllib.request as u; print(u.urlopen('http://localhost:8125/health').read().decode())"
   # Helm
   kubectl -n <namespace> exec deploy/content-external -c content-external -- python -c \
     "import urllib.request as u; print(u.urlopen('http://localhost:8125/health').read().decode())"
   ```

   Expect `"status": "ok"`, `"sink": "object_store"`,
   `"store_backend": "azure_blob"`, `"chunk_profile": "azure_native"`,
   `"work_dir": "/var/lib/content-external"`. `last_run` is `null` on a fresh
   install; it lives on the work volume, so a redeploy keeps the previous run.
2. **Startup log.** The `content-external config` line echoes every setting
   with secrets masked. Check `content_external_store_backend=azure_blob`,
   `azure_storage_container=<your container>` (`[unset]` means it is empty),
   `vault_secret_path=blob/connections/azure_blob/content`,
   `ckb_ruuter_internal=<staging's Ruuter-internal>/ckb`,
   `ckb_vault=<staging's Vault>`, and the
   `memory budget … within container limit` line that follows it. A
   `content-external config CONTENT_EXTERNAL_STORE_BACKEND=azure_blob but …
   empty` warning names any destination variable still unset; every run
   fails with `ConfigurationError` until it is fixed. An `agency_guard`
   warning at startup is normal if Ruuter-internal or Resql was still
   starting.

   If the container exits at startup instead (a restart loop, or
   `CrashLoopBackOff` on Helm), its log names the reason. `CKB_RUUTER_INTERNAL
   is empty` or `CKB_VAULT is empty` means `constants.ini` was not mounted or
   lacks the key (Steps [4A](#step-4a--compose-configure-and-deploy) item 3,
   [4B](#step-4b--helm-configure-and-deploy) item 3). `CKB_QUERY_TIMEOUT … is
   below 30` and `EXPORT_PAGE_SIZE … is above 5000` mean an override is
   outside the limits in the
   [configuration reference](#configuration-reference).
3. **Vault token.** The agent must have written a non-empty token:

   ```bash
   # Compose
   docker compose exec content-external sh -c 'test -s /agent/out/token && echo token ok'
   # Helm (tokenMountPath defaults to /vault/agent)
   kubectl -n <namespace> exec deploy/content-external -c content-external -- \
     sh -c 'test -s /vault/agent/token && echo token ok'
   ```

4. **Export index.** It must exist (blocker 2):

   ```sql
   SELECT indexname FROM pg_indexes
   WHERE schemaname = 'data_collection' AND tablename = 'source_file'
     AND indexname = 'idx_source_file_agency_base_updated';
   ```

5. **Timer and cron jobs.** `/health` on content-external shows
   `export_schedule.state` `inactive` (with `BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID` still
   empty) or `unknown` (CKB not reachable yet). The empty constant logs one
   WARNING at startup, `content-external schedule: no export will run:
   BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID is empty in CKB's constants.ini`; it is
   expected until Step 7 and not repeated at every poll.
   `export_schedule.change_reason` is `startup:chatbot_domain_not_configured`.
   CronManager's log lists
   `trigger_content_drain` and `trigger_content_reconcile` with trigger
   `false`, and their two scripts are present under `/app/scripts`.
6. **CKB read flows.** Content-external reads CKB only through three
   Ruuter-internal flows (blocker 4). Call one from inside the
   content-external container, so the check also proves the network path
   and the `CKB_RUUTER_INTERNAL` value:

   ```bash
   # Compose (Helm: kubectl -n <namespace> exec deploy/content-external -c content-external -- python -c …)
   docker compose exec content-external python -c \
     "import urllib.request as u; print(u.urlopen('http://ruuter-internal:8089/ckb/content-external/agencies?page=1&pageSize=1&sorting=name%20asc').read().decode())"
   ```

   Use staging's `CKB_RUUTER_INTERNAL` in place of
   `http://ruuter-internal:8089/ckb`. Expect `{"response":[…]}` holding the
   one agency. An `HTTP Error` instead says what is wrong:
   - **300** (empty body): the `content-external/*` flows are not deployed
     (blockers 1, 4 and 5). This is how the chart's Ruuter image
     (`ghcr.io/buerokratt/ruuter:v2.2.1`) answers a path with no flow behind
     it; it never answers 404. A locally built Ruuter (Compose) answers 500
     instead.
   - **300** (`{"response":null}`): the flow is deployed but a step failed,
     usually Resql unreachable or timed out. The chart's image answers an
     aborted flow 300 as well; the causes are those of **500** below.
   - **400** (`missing_param`): the flows and the image come from different
     releases, so the allowlist and the code no longer match.
   - **500:** Resql is unreachable or timed out, Ruuter did not load
     `constants.ini` (blocker 6), or, on a locally built Ruuter, the flows
     are not deployed. Ruuter-internal's log has the cause.
   - **502** (`resql_error`): Resql answered with an error.

   The other two flows, `content-external/export-watermark` and
   `content-external/export-documents`, are exercised by the sample run in
   Step 6; [RUNBOOK.md](../RUNBOOK.md) shows how to call them by hand.
7. **Agency id.** Note the agency's `base_id` for Step 6 (one agency per
   deployment). The flow above returns it too:

   ```sql
   SELECT DISTINCT base_id, name FROM agency_management.agency;
   ```

## Step 6 — First run (bootstrap)

The first export publishes the whole corpus into the empty container. Do it
by hand, with the schedule still off. This follows
[RUNBOOK.md — First deployment (bootstrap)](../RUNBOOK.md#first-deployment-bootstrap).

Run the CLI inside the content-external container, which has the configured
environment: prefix each command with `docker compose exec content-external`
(Compose) or `kubectl -n <namespace> exec deploy/content-external -c content-external --`
(Helm).

1. **Keep the deployment unarmed:** leave `BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID` empty in
   `constants.ini` (Helm: leave `ruuterInternal.chatbotWidgetDomainId` unset). The export timer then stays `inactive` and nothing fires,
   whatever the chatbot's toggle says, until Step 7 sets it.
2. **Sample of 25** proves CKB access, Vault and Azure end to end:

   ```bash
   python -m exporter.run_sync --agency-id <agency_base_id> --limit 25 --output-json -
   ```

   Expect `outcome: success`, `first_run_probe: empty`, `new_count` up to 25
   and `publish_failed_count: 0`. Then look in the container: under
   `content/agencies/`, per document a `chunks/` folder and nothing else (no
   `metadata.json`, no `manifest.json`), and the manifest under `_control/`:

   ```bash
   az storage blob list --account-name <account> --auth-mode login \
     --container-name ckb-content-external-staging \
     --prefix content/agencies/<agency_base_id>/ --query "[].name" -o tsv | head
   az storage blob list --account-name <account> --auth-mode login \
     --container-name ckb-content-external-staging \
     --prefix content/_control/manifests/ --query "[].name" -o tsv
   ```

   A run refused before the export starts (a bad Vault secret, a missing
   setting) prints no report. Its reason is in the `content-external error`
   log line and in `/health`'s `last_run.error_type`.

3. **Full export,** keeping the report:

   ```bash
   python -m exporter.run_sync --agency-id <agency_base_id> \
     --output-json /var/lib/content-external/bootstrap-report.json
   ```

   It continues from the sample's manifest. Large corpora checkpoint every
   250 documents (`BOOTSTRAP_CHECKPOINT_EVERY`), so an interrupted run resumes.
4. **Read the report:** `outcome`, `new_count`, `skipped_count` with
   `skipped_reasons`, `dead_lettered_count`, `publish_failed_count` and
   `duration_seconds`. Resolve failures before going on. A large skipped count
   on a fresh CKB is expected: documents still scraping, cleaning or
   `in_review` are held back. Uploaded files are published, with an empty
   `source_url`.
5. **Spot-check** a few document ids from the report against the container:
   each has as many chunks as the manifest records, and every chunk blob
   carries the document's `source_url`, `source` and `chunk_count`.
6. **Lock in the manifest:** set `DIFF_ON_MISSING_MANIFEST=fail` and
   redeploy. On Compose, add it as a new `environment` line of the
   `content-external` service. On Helm, add it to the deploy job's
   `--set-json 'contentExternal.extraEnv=[{"name":"DIFF_ON_MISSING_MANIFEST","value":"fail"}]'`.
   From now on, a missing manifest fails the run instead of silently starting
   a second first run.

## Step 7 — Enable the schedule

**First, connect the chatbot's toggle.** The export, drain and reconcile all
ask the chatbot's **LLM module active** toggle before they run. They run only
while it is OFF; see the [toggle gate](../README.md#the-chatbots-llm-module-toggle-gates-all-three-jobs)
and [Schedule](../README.md#schedule).
Set `BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID` in [`constants.ini`](../../constants.ini) to the
UUID of the chatbot widget domain whose toggle governs this deployment.
`resql-users` must reach the chatbot's `byk` database. Like `CENTOPS_*`, the
value is per deployment:

- **Compose:** edit the checkout's `constants.ini`, then
  `docker compose restart ruuter-internal`.
- **Helm:** add `--set ruuterInternal.chatbotWidgetDomainId=<uuid>` to the
  deploy job and redeploy. The chart writes it into ruuter-internal's
  `constants.ini` and restarts ruuter-internal itself (a `checksum/constants`
  pod annotation); nothing is committed. The render fails on a value that is
  not a UUID, and on a Windows checkout, where the `charts/ckb/constants.ini`
  link is a text file.

Check the gate. With the toggle ON the answer must be `"run":false` with
`"reason":"llm_module_active"`; with it OFF, `"run":true`:

```bash
curl -fsS '<ruuter-internal>/ckb/pipeline/content-export-status'
```

**Nothing is changed on the chatbot side.** content-external reads the toggle
itself every `EXPORT_SCHEDULE_POLL_SECONDS` (default 300) through the same
`content-export-status` flow: toggle OFF starts its export timer (an export at
once, then hourly), toggle ON stops it (nothing fires). A switch takes effect
within one poll interval.

**Start the export schedule** by waiting for the next poll, or directly:

```bash
curl -fsS '<ruuter-internal>/ckb/pipeline/content-export-sync'
curl -fsS '<content-external>/health'   # export_schedule.state: active with the toggle OFF
```

The drain and reconcile are CronManager jobs in
[`DSL/CronManager/scheduler.yml`](../../DSL/CronManager/scheduler.yml) and
ship as `trigger: "false"`. Enable them in this order, keeping the value
quoted:

| Order | Job | Set `trigger:` to | When |
| --- | --- | --- | --- |
| 1 | `trigger_content_drain` | `"0 47 */1 * * ?"` (hourly at :47) | Any time; it only reports while `DRAIN_DELETES_ENABLED` is off |
| 2 | `trigger_content_reconcile` | `"0 35 3 * * ?"` (daily at 03:35) | Any time; it only reports while `RECONCILE_REPAIR_ENABLED` is off |

How the change reaches CronManager:

- **Compose:** edit the file in the checkout, then
  `docker compose restart cron-manager`.
- **Helm:** CronManager clones `scheduler.yml` from git when its pod starts
  (blocker 5), so commit the change to what it clones, then
  `kubectl -n <namespace> rollout restart deploy/cron-manager`.

Then switch on the destructive halves, each after a dry cycle:

1. **Drain deletes** (retries deletes the destination refused). Run one full
   cycle dry, read the candidates against CKB (each should really be deleted,
   excluded or `not_found`), then set `DRAIN_DELETES_ENABLED=true`:

   ```bash
   python -m exporter.run_ops drain --agency-id <agency_base_id> --dry-run
   ```

2. **Reconcile repair** (removes orphaned tail chunks). Let one daily
   reconcile report, then set `RECONCILE_REPAIR_ENABLED=true`.
3. **Leave `STALE_SWEEP_ENABLED` off:** the object-store sink reports
   `not_supported`.
4. **Verify the first real delete.** Azure deletes go through the Blob Batch
   API, which could not be verified before staging: the Azurite emulator
   rejects batch requests with an account key and a SAS alike, while
   single-blob deletes work. After the first exclusion or removal in CKB,
   check that the run logged no `document deletes unresolved` warning and
   that a drain reports `still_unresolved=0`. If deletes stay unresolved,
   check the credential's delete permission and that nothing between the
   service and the account (a proxy or firewall) blocks `comp=batch`
   requests. Unlike S3, Azure has no setting to fall back to one-by-one
   deletes, so a persistent refusal needs a code change. A refused delete is
   never lost: it waits in the drain journal.

Where each flag goes: on Compose, uncomment its line in the
`content-external` service of `docker-compose.yml`. On Helm, add it to the
same `extraEnv` list as `DIFF_ON_MISSING_MANIFEST`, keeping the earlier
entries, since each `--set-json` replaces the list:

```bash
--set-json 'contentExternal.extraEnv=[{"name":"DIFF_ON_MISSING_MANIFEST","value":"fail"},{"name":"DRAIN_DELETES_ENABLED","value":"true"},{"name":"RECONCILE_REPAIR_ENABLED","value":"true"}]'
```

To run one export through the gate by hand, as a tick does:

```bash
curl -fsS '<ruuter-internal>/ckb/pipeline/content-export'
```

To run the drain or reconcile job by hand, including while it is disabled:

```bash
curl -fsS -X POST '<cron-manager>/execute/scheduler/trigger_content_drain'
```

Some CronManager versions answer a repeated `POST /execute` with 500
(`ClassCastException`) although the job ran: check `/health` instead of
curl's exit code.

## Step 8 — Day-2 operation and troubleshooting

Read `last_run.outcome` on `/health`, not its status code: `/health` stays 200
after a failed run on purpose. Each run also logs one
`content-external run …` line with every count, and a failure before the
export adds a `content-external error` line with the sanitised cause.

**Alerts to agree with ops** (from [README.md](../README.md#the-alert-thresholds-to-agree-with-ops)):

| Signal | Threshold |
| --- | --- |
| `last_run.consecutive_failures` | ≥ 2 (one failure is the design retrying) |
| Time since the last `success` or `unchanged` | > 6 hours |
| `last_run.consecutive_busy` rising | Runs exceed the hourly interval: lengthen the interval |

**Troubleshooting:**

| Symptom | Cause | Fix |
| --- | --- | --- |
| Container exits at startup: `CKB_RUUTER_INTERNAL is empty` or `CKB_VAULT is empty` (or `must be an http(s):// URL`) | `constants.ini` is not mounted at `/app/constants.ini`, or lacks the key | Fix `constants.ini` ([4A](#step-4a--compose-configure-and-deploy) item 3, [4B](#step-4b--helm-configure-and-deploy) item 3) and restart content-external |
| Container exits at startup: `AZURE_SEARCH_ENDPOINT is empty`, or `AZURE_SEARCH_ENDPOINT must be an https:// URL (it is sent an admin key)` | The search indexer trigger is on (`AZURE_SEARCH_VAULT_SECRET_PATH` set) but its address was not set (the repo ships it empty), or was given as `http://` | Set `AZURE_SEARCH_ENDPOINT=https://{service_name}.search.windows.net` in `constants.ini` and restart content-external ([2.5](#25-optional--the-azure-ai-search-indexer-secret)). Helm refuses to render either case: see the next row |
| `helm template`/`upgrade` fails: `contentExternal.azure.searchVaultSecretPath ... needs the search service's address`, or `searchEndpoint must be one https:// URL` | The trigger is on without `contentExternal.azure.searchEndpoint`, or it is not one `https://` URL | `--set 'contentExternal.azure.searchEndpoint=https://{service_name}.search.windows.net'`, in single quotes ([2.5](#25-optional--the-azure-ai-search-indexer-secret)) |
| `helm template`/`upgrade` fails: `charts/ckb/constants.ini has no CKB_RUUTER_INTERNAL=http(s)://... line` | Rendered from a Windows checkout, where the `charts/ckb/constants.ini` link is a text file holding `../../constants.ini`; or the key really is missing | Render from Linux or CI (or a checkout with `core.symlinks=true`); otherwise add the key to the root `constants.ini` |
| Container exits at startup: `CKB_QUERY_TIMEOUT … is below 30` or `EXPORT_PAGE_SIZE … is above 5000` | An override outside the limits the Ruuter flows impose | Remove the override, or lower `EXPORT_PAGE_SIZE` instead of raising the timeout |
| `failed`, `error_type: ConfigurationError` | The Vault secret still holds `REPLACE_ME`, has two credential forms, has a query string on `account_url`, Vault answered 403/404, or the agent token file is missing or expired. On Helm, a 403 with a valid token usually means `CKB_VAULT` names a different Vault from `vaultAgent.vaultAddr` | Fix the secret ([2.1](#21-write-the-secret)), the policy ([2.2](#22-policy)), the agent's login ([2.3](#23-agent-authentication)), or `CKB_VAULT` ([4B](#step-4b--helm-configure-and-deploy) item 3) |
| `failed`, `error_type: StoreError` | Vault unreachable or 5xx (retryable), or Azure refused or the container does not exist. A Vault that is unreachable on every run usually means `CKB_VAULT` is still `http://vault:8200` | Retryable: nothing, the next tick retries. Otherwise check `CKB_VAULT`, the container name, the credential's role and the network path |
| Central Vault ([2.4](#24-variant--the-shared-central-vault-helm)): `failed`, `ConfigurationError`, `Vault returned HTTP 403` or `404` | 403: central's policy does not cover the `<prefix>/…` path in `VAULT_SECRET_PATH`, or `CKB_VAULT` and `vaultAgent.vaultAddr` name different Vaults. 404: nothing written at that path yet | Run the check at the end of 2.4. Policy and secret are the platform team's to fix; the two addresses are yours |
| `failed`, `Ruuter-internal read failed (HTTP 300: …)` (`agency count` or `CKB read /content-external/…`) | The chart's Ruuter image answers 300 both for a missing flow (never 404) and for an aborted one, so the causes are those of the next row: the `content-external/*` flows not in ruuter-internal, or Resql unreachable or timed out (a locally built Ruuter answers 500) | Read ruuter-internal's log for the flow ([RUNBOOK](../RUNBOOK.md#a-run-fails-with-http-300-or-500-from-a-ckb-read)). `Received request for non existent DSL`: deploy the DSL from the same release as the image (blockers 1, 4 and 5), then restart ruuter-internal. A failed Resql step: as the next row |
| `failed`, `Ruuter-internal read failed (HTTP 500: …)` | Ruuter aborted the flow: Resql unreachable or past the step's 25 s timeout, a page over the flow's 8 MB limit, the flow missing, or Ruuter without `constants.ini` (blocker 6). Never retried, because the query may still be running | Read ruuter-internal's log for the flow. For timeouts or the size limit, lower `EXPORT_PAGE_SIZE`; for a slow first page, check the export index (Step 5.4) |
| `failed`, `Ruuter-internal read failed (HTTP 400)` | A param the code sends is not in the flow's allowlist: flows and image are from different releases | Deploy both from the same release |
| `failed`, `Ruuter-internal read failed (HTTP 502)` | Resql answered every retry with an error | Check resql-ckb's log and its database connection (blocker 7 on Helm) |
| `failed` naming `AZURE_STORAGE_CONTAINER` or `VAULT_SECRET_PATH` | The setting is empty | Set it ([4A](#step-4a--compose-configure-and-deploy) / [4B](#step-4b--helm-configure-and-deploy)) |
| `failed`, `StoreError`: `CKB reads require …` (any of `S3_ENDPOINT_URL`, `S3_BUCKET_NAME`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`) | A setting for CKB's own bucket is empty; none has a default in code | Compose: the root `.env` ([4A](#step-4a--compose-configure-and-deploy) item 2). Helm: `contentExternal.sourceBucket.*` and its Secret ([4B](#step-4b--helm-configure-and-deploy) items 1–2) |
| First run fails with `NonEmptyDestination` | The container already holds objects but no manifest | Use an empty container |
| `export_schedule.state` stays `unknown` | content-external cannot reach Ruuter-internal's `pipeline/content-export-status`, or Ruuter lacks the DSL or `constants.ini` (blockers 4–6) | Check `CKB_RUUTER_INTERNAL` in `constants.ini` and Ruuter-internal's log for `pipeline/content-export-status`; the timer asks again every minute |
| `export_schedule.state` `inactive` with the toggle OFF | `change_reason` names it: a skip such as `chatbot_domain_not_configured`, or no poll yet since the toggle changed (`last_poll_at`) | Fix the reason, then wait for the next poll or call `pipeline/content-export-sync` |
| Log `no export will run: BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID ...` (WARNING) | The constant is empty, or names no active chatbot widget domain (the line shows the value). Logged once when first seen, again only if it changes | Set it to the right UUID in `constants.ini` and restart ruuter-internal; the next poll logs `now names an active chatbot widget domain` |
| `export_schedule.last_poll_result` is `unreachable` or `toggle_unreadable` | The poll could not read the toggle; the timer keeps its state | Check ruuter-internal, `resql-users` and its connection to the chatbot's `byk` database; the next poll retries |
| `export_schedule.last_tick_result` is a skip reason | The [toggle gate](../README.md#the-chatbots-llm-module-toggle-gates-all-three-jobs) said skip | Act on the `reason`: [RUNBOOK.md — Operating the export](../RUNBOOK.md#operating-the-export) |
| `export_schedule.last_tick_result: http_300` (chart) / `http_500` (local), or `unreachable` | `http_*`: CKB's `pipeline/content-export` flow failed, usually its POST back to content-external, or Resql. `unreachable`: Ruuter-internal did not answer at all, e.g. while it restarts. `http_300` once, right after content-external's pod starts, is expected (its Service is not routing yet) | Nothing if the retry 30 s later says `started`. Otherwise read ruuter-internal's log and check the network path and `CKB_CONTENT_EXTERNAL`; the tick is retried with backoff, never more than the interval apart (`consecutive_tick_failures`, `next_tick_at`) |
| `export_schedule.last_tick_result: no_agency` | CKB has no agency yet: not a failure, so the next tick is a full interval later | Create the agency in the backoffice ([Step 6](#step-6--first-run-bootstrap)); the next tick exports |
| Every tick `busy` | A run, drain or reconcile holds the lock past the next tick | Read `duration_seconds`; lengthen the interval |
| `document deletes unresolved; journalled for the drain`, and deleted documents still in the container | Azure refused the batch delete. The run still commits; the deletes wait in the journal | Check the credential can delete, and that Blob Batch requests reach the account. The drain retries every hour; `reconcile` shows the leftovers as `unrecorded_documents` |
| Fewer documents in Azure than in the GUI | Only `finished` rows publish | Compare `skipped_reasons` in the report, not totals |
| Uploaded files missing right after an upgrade from a build that skipped them | A quiet agency stops at Gate 1 until CKB changes | Run `python -m exporter.run_sync --agency-id <id> --force` once |
| A document stuck after an edit | Dead-lettered: its sidecar or content is invalid | [RUNBOOK.md — Dead-lettered documents](../RUNBOOK.md#dead-lettered-documents) |
| `legacy_layout_waiting` above 0 for more than a day (run line, `/health` `last_run.legacy_layout_waiting_count`) | After an [upgrade](#upgrading-from-an-earlier-build): a document still in the earlier layout cannot republish, usually a row in `in_review` or a dead-lettered document. Its `metadata.json` stays indexed until it publishes. Quiet ticks are not affected | Find its id in the `waiting:` WARNING of the migrating run and check it in CKB ([RUNBOOK](../RUNBOOK.md#migrating-an-object-store-destination-to-self-describing-chunks)) |

**Stopping and undoing:**

- **Pause exports:** switch **LLM module active** ON in Chatbot settings for
  the configured domain. At the next poll the export timer stops and nothing
  fires; switching it OFF starts an export at the next poll, which catches
  up, and the hourly ticks resume.
- **Stop exports regardless of the toggle:** empty `BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID`
  and restart ruuter-internal (Helm: redeploy with
  `ruuterInternal.chatbotWidgetDomainId` empty), then call `pipeline/content-export-sync`. The gate
  skips with `chatbot_domain_not_configured` and the timer stops.
- **Empty the destination:** with exports stopped,
  `python -m exporter.run_ops purge --agency-id <id> --confirm <id>`. The
  manifest is kept empty; re-enabling the export republishes everything
  ([RUNBOOK.md — Purging an agency](../RUNBOOK.md#purging-an-agency-j7-j8)).
- **Never** point the service at a different container while keeping the
  same settings and expect it to carry over: the manifest lives in the
  container, so a new container is a new first run.

## Upgrading from an earlier build

A container exported by an earlier build holds the manifest at
`content/agencies/<agency>/manifest.json`. It also holds chunk blobs without
the document's metadata, plus a `metadata.json` per document. The indexer
indexed both as junk search documents. The current build fixes the container
itself. None of it needs a purge or an operator step, but check each part.

**Before deploying,** check that the indexer's data source points at
`content/agencies/`, with deletion detection ([2.5](#25-optional--the-azure-ai-search-indexer-secret)).
If the trigger is wanted, switch it on in the same deploy as the new image,
or before it. The migrating run then runs the indexer itself.

**1. The manifest moves.** The first run copies it to
`content/_control/manifests/<agency>/manifest.json` and deletes the old key on
commit:

```
manifest migrated from content/agencies/<agency>/manifest.json to content/_control/manifests/<agency>/manifest.json
legacy manifest content/agencies/<agency>/manifest.json deleted
```

A `legacy manifest ... could not be deleted` WARNING is retried on every
commit; it is never a failed run. **Do not roll back past this build**
without first copying the manifest back to its old key: an older build looks
only there
([RUNBOOK](../RUNBOOK.md#manifest-location-temporary) has the copy command).

The move is made by whatever loads the manifest first, not only an export:
a `reconcile` without `--repair`, a `drain --dry-run` or a purge also moves
it. To keep a rollback cheap, copy the manifest blob aside before running
anything on the new build.

**2. The chunks get their metadata.** The same run finds every document with
a `metadata.json`, republishes it in full even though nothing changed in CKB,
then deletes the `metadata.json`
([RUNBOOK](../RUNBOOK.md#migrating-an-object-store-destination-to-self-describing-chunks)).
Expect, with N the number of published documents:

```
run <id>: N document(s) are in the earlier layout (a metadata.json beside chunks without the record); republishing them and removing the metadata.json
run <id>: earlier layout: N metadata.json removed, 0 document(s) left for the next run
```

The report shows `legacy_layout_republished_count: N` and
`legacy_records_removed_count: N`. The run takes about as long as the first
full export. To run it at once rather than at the next tick, use the
Step 6 command (`python -m exporter.run_sync --agency-id <agency_base_id> --output-json <path>`).

The next run lists the container once more, finds nothing, and writes
`/var/lib/content-external/_layout/<agency>.verified`. From then on a quiet tick
never lists the container. If a run logs `document(s) left for the next run`
or `could not list the destination for the earlier layout`, the run still
succeeded and a later one retries. A document named `waiting:` there (its row
is in review, or a guard holds it) keeps its `metadata.json` until it can
publish. The run records what is left in
`/var/lib/content-external/_layout/<agency>.pending`, and later runs read that
instead of listing, so a waiting document does not keep quiet ticks walking.
`legacy_layout_waiting` (the run line, and `/health`'s
`last_run.legacy_layout_waiting_count`) counts it, and the `.verified` marker
appears only after it publishes.

Check that no `metadata.json` is left (expect no output) and that a chunk
carries `source_url`, `agency_id`, `chunk_count` and `source.page_title`:

```bash
az storage blob list --account-name <account> --auth-mode login \
  --container-name ckb-content-external-staging \
  --prefix content/agencies/<agency_base_id>/documents/ \
  --query "[?ends_with(name,'metadata.json')].name" -o tsv
```

**3. The junk search documents leave the index.** With deletion detection,
the next indexer run removes the documents built from the deleted
`metadata.json` and `manifest.json` blobs. Without it, delete them by hand.
If the index maps `metadata_storage_name`, find them with a search filtered on
`metadata_storage_name eq 'metadata.json' or metadata_storage_name eq 'manifest.json'`.
Then delete each by its key with `"@search.action": "delete"` on
`/indexes/<index>/docs/index`. Otherwise, a `metadata.json` document is the
one with no `text` and no `chunk_id`.

## Configuration reference

Every setting is an environment variable of the content-external service.
"Compose" means the root `.env` unless it says the `docker-compose.yml`
service; "Helm" means a value under `contentExternal` in
`charts/ckb/values.yaml`, overridden with `--set` in the deploy job.
`CKB_RUUTER_INTERNAL`, `CKB_VAULT` and `AZURE_SEARCH_ENDPOINT` are the
exception: they are read from `constants.ini` (no defaults in code), and an
environment variable of the same name overrides the file.

### Endpoints in constants.ini

Every service address the pipeline uses lives in the root
[`constants.ini`](../../constants.ini), never in code. Compose mounts it from
the checkout; Helm renders `charts/ckb/constants.ini` (a link to it) into
ruuter-internal's and content-external's ConfigMaps, so on Helm a change means
editing the file in the checkout the deploy job renders from. Two lines are
the exception: they are per deployment, so the repo ships them empty and the
chart sets them from values (`ruuterInternal.chatbotWidgetDomainId`,
`contentExternal.azure.searchEndpoint`), with no file edit. The other defaults
match the chart's own Service names and ports; change a line only if staging
names or exposes that service differently.

| Constant | Default | Read by | Used for |
| --- | --- | --- | --- |
| `CKB_RUUTER_INTERNAL` | `http://ruuter-internal:8089/ckb` | content-external | Every CKB read and the toggle poll. Must end in `/ckb`. Required: startup refuses without it |
| `CKB_VAULT` | `http://vault:8200` | content-external (and cleaning) | Reading the Azure secret. Required on Azure. Helm: must equal `vaultAgent.vaultAddr`, or override it in `extraEnv` ([4B](#step-4b--helm-configure-and-deploy) item 3) |
| `CKB_CONTENT_EXTERNAL` | `http://content-external:8125` | ruuter-internal | The export, sync, drain and reconcile flows calling content-external. Helm: must match `contentExternal.nameOverride` and `contentExternal.service.port` |
| `CKB_RESQL` | `http://resql-ckb:8090/ckb` | ruuter-internal | The `content-external/*` read flows and `list_agencies`. Helm: must match `resqlCkb.nameOverride` and its port |
| `CKB_USERS_RESQL` | `http://resql-users:8087/users` | ruuter-internal | The toggle read. Supplied by the surrounding Bürokratt deployment, not this chart (blocker 10) |
| `BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID` | empty | ruuter-internal | Which chatbot widget's toggle gates the export ([Step 7](#step-7--enable-the-schedule)). Helm: `ruuterInternal.chatbotWidgetDomainId`, no file edit |
| `AZURE_SEARCH_ENDPOINT` | empty; set it to `https://{service_name}.search.windows.net` (Helm: `contentExternal.azure.searchEndpoint`) | content-external | The search indexer trigger ([2.5](#25-optional--the-azure-ai-search-indexer-secret)); `{service_name}` is typed literally and filled from the Vault secret. Required only while the trigger is on; https:// only. Another host only for a sovereign cloud or a private endpoint |

ruuter-internal and content-external read the file only at startup. On
Compose restart them after a change; on Helm the `checksum/constants`
annotations restart them on the next deploy.

**Required for staging on Azure:**

| Setting | Staging value | Compose | Helm |
| --- | --- | --- | --- |
| `CONTENT_SINK` | `object_store` | fixed in `docker-compose.yml` | `env` in `values.yaml` |
| `CONTENT_EXTERNAL_STORE_BACKEND` | `azure_blob` | `.env` | `storeBackend` |
| `AZURE_STORAGE_CONTAINER` | your container name | `.env` | `azure.container` |
| `CHUNK_PROFILE` | `azure_native` | fixed in `docker-compose.yml` | `env` in `values.yaml` |
| `CONTENT_WORK_DIR` | `/var/lib/content-external` | fixed in `docker-compose.yml` | from `workDir` |
| `VAULT_SECRET_PATH` | `blob/connections/azure_blob/content` | fixed in `docker-compose.yml` | `azure.vaultSecretPath` (default) |
| `CKB_RUUTER_INTERNAL` | `http://ruuter-internal:8089/ckb` | `constants.ini`, mounted at `/app/constants.ini` | `constants.ini`, mounted by `content-external-configmap.yaml` |
| `CKB_VAULT` | your Vault URL | `constants.ini` | `constants.ini`, or `extraEnv`. Not set by `vaultAgent.vaultAddr`, which is the sidecar's own address; keep the two equal |
| `VAULT_TOKEN_PATH` | the agent's token file | fixed: `/agent/out/token` | set by the sidecar: `/vault/agent/token` |
| `S3_ENDPOINT_URL`, `S3_BUCKET_NAME`, `AWS_REGION` | CKB's bucket | `.env` | `sourceBucket` |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | CKB bucket key (`GetObject`) | `.env` (shared with file-processing) | `sourceBucket.secret` |
| Vault agent on | — | `COMPOSE_PROFILES=azure-blob` | `vaultAgent.enabled: true` |

**Optional, with their defaults.** On Compose, add each as an `environment`
line of the `content-external` service; on Helm, add it to
`contentExternal.extraEnv`.

| Setting | Default | Notes |
| --- | --- | --- |
| `DIFF_ON_MISSING_MANIFEST` | `first_run` | Set `fail` after the bootstrap (Step 6.6) |
| `DRAIN_DELETES_ENABLED` | `false` | `true` after a dry drain cycle (Step 7) |
| `RECONCILE_REPAIR_ENABLED` | `false` | `true` after a report-only reconcile (Step 7) |
| `STALE_SWEEP_ENABLED` | `false` | Leave off; not supported on the object-store sink |
| `EXPORT_CONCURRENCY` | `4` | 1–16. Raising it means raising the memory limit |
| `MAX_DOCUMENT_BYTES` | `20971520` (20 MiB) | Larger documents are skipped as `content_too_large` |
| `BOOTSTRAP_CHECKPOINT_EVERY` | `250` | First-run manifest checkpoint interval |
| `EXPORT_PAGE_SIZE` | `1000` | Rows per page, at most 5,000 (startup refuses more): the export-documents flow buffers at most 8 MB of a page |
| `CKB_QUERY_TIMEOUT` | `35` s | At least 30 (startup refuses less): it must stay above the flows' 25 s step timeout. A timeout or Ruuter 500 fails the run; neither is retried |
| `EXPORT_SCHEDULE_INTERVAL_SECONDS` | `3600` | At least 60. Time between exports while the toggle is OFF |
| `EXPORT_SCHEDULE_POLL_SECONDS` | `300` | At least 60. Time between toggle reads; the longest a switch takes to start or stop exports |
| `REQUIRE_METADATA_SIDECAR` | `true` | Keep on: documents without metadata cannot be cited |
| `SINK_FAILURE_ABORT_THRESHOLD` | `25` | Consecutive permanent publish failures before the run aborts |
| `CONTENT_EXTERNAL_PREFIX` | `content` | Key prefix inside the container |
| `EXTERNAL_S3_*` | empty | S3 destination only; not read on Azure |
| `AZURE_SEARCH_VAULT_SECRET_PATH` | empty (off) | The search indexer trigger ([2.5](#25-optional--the-azure-ai-search-indexer-secret)): `content-external/azure_search`. Compose: `.env`. Helm: `azure.searchVaultSecretPath`, **not** `extraEnv` (the chart refuses it there) |

## Appendix — the llm-module sink instead

Use this only once the [ingest contract](llm-module-ingest-contract.md) has
written sign-off and the llm-module implements it. The cutover order is in
[llm-module-cutover.md](llm-module-cutover.md). The differences from the steps
above:

- **Settings** (instead of the Azure ones):

  | Setting | Value |
  | --- | --- |
  | `CONTENT_SINK` | `llm_module` |
  | `LLM_MODULE_BASE_URL` | `https://…` (HTTPS only) |
  | `LLM_MODULE_COLLECTION` | the new physical collection, never the retrieval alias, `contextual_chunks_azure` or `contextual_chunks_aws` |
  | `LLM_MODULE_PROTECTED_COLLECTIONS` | the retrieval alias and any live collection, comma-separated |
  | `LLM_MODULE_VAULT_SECRET_PATH` | `content-external/llm_module` |
  | `CHUNK_PROFILE` and `LLM_MODULE_CHUNK_PROFILE_CONFIRMED` | the same preset, chosen from the embedder's token limit |
  | `MANIFEST_STORE_BACKEND`, `MANIFEST_STORE_ENDPOINT_URL`, `MANIFEST_STORE_BUCKET`, `MANIFEST_STORE_PREFIX` | a separate store for the manifest; required, since an HTTP API cannot hold one |
  | `LLM_MODULE_ENABLE_METADATA_MERGE` | `false` until the llm-module confirms all-or-nothing merges |

- **Vault:** the llm-module bearer token goes in
  `secret/content-external/llm_module` (key `token`), covered by the same
  policy. The agent runs with `COMPOSE_PROFILES=llm-module` or
  `vaultAgent.enabled: true`.
- **Bootstrap:** into a new collection beside the live one, as the cutover
  plan describes.
- **The toggle gate is backwards for this sink.** The gate runs the jobs only
  while **LLM module active** is OFF, but this sink is wanted while it is ON.
  Change the gate before scheduling an `llm_module` deployment.

## Checklist

- [ ] Blockers 1–2 (and 3–10 on Helm) cleared; image, DSL and chart all from the same release
- [ ] Every entry in [Endpoints in constants.ini](#endpoints-in-constantsini) points at staging (Helm: `CKB_VAULT` equals `vaultAgent.vaultAddr`)
- [ ] `content-external/agencies` answers from inside the content-external container (Step 5.6)
- [ ] Azure container created; credential created and scoped to it
- [ ] Vault secret written with `kv put`; placeholders gone
- [ ] Vault policy present; agent login works (daily `vault-init` on Compose, Kubernetes role on Helm)
- [ ] Central Vault only (2.4): prefix, secret, policy, non-expiring AppRole and namespace Secret provided by the platform team; `CKB_VAULT` in `extraEnv` equals `vaultAgent.vaultAddr`; the 2.4 check returns `200`
- [ ] CKB bucket read key in place
- [ ] Settings in `.env` (Compose) or the deploy job's `--set` flags (Helm); deployed
- [ ] `/health` shows `store_backend: azure_blob`; token file present; export index present
- [ ] Sample of 25 succeeded and objects visible in the container
- [ ] Full bootstrap succeeded; report read; spot-checked
- [ ] `DIFF_ON_MISSING_MANIFEST=fail` set
- [ ] `BUROKRATT_CHATBOT_WIDGET_DOMAIN_ID` set; `pipeline/content-export-status` answers `run:false`/`llm_module_active` with the toggle ON, and `run:true` with it OFF
- [ ] Within one poll interval of switching the toggle OFF, `export_schedule.state` is `active` and `last_run` shows an export; within one of switching it ON, `inactive` and no further ticks
- [ ] Drain and reconcile enabled; destructive flags on after a dry cycle
- [ ] First real delete confirmed in Azure (no unresolved deletes; drain `still_unresolved=0`)
- [ ] Indexer trigger (optional, 2.5): indexer, data source on `<prefix>/agencies/` with deletion detection, and index exist; `content-external/azure_search` holds an admin key; `AZURE_SEARCH_ENDPOINT` set to `https://{service_name}.search.windows.net` (Helm: `contentExternal.azure.searchEndpoint`); a run logs `indexer_trigger=triggered` and the indexer's history shows the run
- [ ] Upgrade from an earlier build only: manifest blob copied aside before the first run (for rollback); manifest under `content/_control/manifests/` and the old key gone; no `metadata.json` left, or each one left named as `waiting:` and counted by `legacy_layout_waiting`; once it is 0, the next run `unchanged` with the `_layout/<agency>.verified` marker; no `metadata.json`/`manifest.json` documents left in the index
- [ ] Alerts agreed with ops
