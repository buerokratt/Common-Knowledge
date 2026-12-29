"""Environment-built configuration for the content-external exporter.

Deliberately unlike cleaning/api/config.py in one respect: there is NO
module-level `settings = Settings()` singleton. Settings are built once in the
FastAPI lifespan (exporter/api/app.py) and injected from there — handlers via
Depends, services as a constructor argument. Nothing under exporter/services/
or exporter/core/ may import a settings object. That is the cross-cutting
Config rule: "injected as constructor arguments, never a module-global
singleton reached into from a service."

Scope note (A10, closed by A12). Every variable in the design's env block is
declared here with its documented default. CONTENT_WORK_DIR is the only
unconditionally required one; everything else is required *conditionally*, and
those conditions are the @model_validator methods at the bottom of Settings —
the four-row startup validation matrix from
content-external-pipeline.md#config-and-secrets.

MANIFEST-STORE RESOLUTION IS ALL-OR-NOTHING (A12, D17). The switch is whether
MANIFEST_STORE_BACKEND is set. When it is empty the manifest store IS the
object-store sink's own store — endpoint, bucket AND prefix all inherited —
and MANIFEST_STORE_* is not used for resolution at all, including
MANIFEST_STORE_PREFIX's non-empty default. (MANIFEST_STORE_PREFIX is still
validated, because a malformed value is a typo worth refusing either way, and
a non-default MANIFEST_STORE_* value left beside an empty backend is warned
about at startup — see warn_on_ignored_manifest_store_settings.)

That last clause is the non-obvious one, so it is spelled out. The design's env
block documents `MANIFEST_STORE_PREFIX=content-manifests`, which reads like a
default that always applies. If resolution merged field-by-field, an
object-store deployment that set nothing would write its manifest under
`content-manifests/...` instead of under CONTENT_EXTERNAL_PREFIX — and
verification 20 requires that such a deployment keep its manifest beside its
own content (`{CONTENT_EXTERNAL_PREFIX}/_control/manifests/...`, written
byte-identically), gaining no configuration at all. So `content-manifests` is
the recommended value for an llm_module deployment (which must set the backend
explicitly anyway), never a default that silently relocates an object-store
deployment's manifest.
"""

import logging
import os
import posixpath
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Literal

import requests
from pydantic import (
    Field,
    HttpUrl,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from exporter.core.constants import (
    CHUNK_PROFILES,
    DEFAULT_CHUNK_PROFILE,
    MAX_CHUNK_ORDINAL,
    SCRAPPED_DATA_COMPONENT,
    ChunkProfile,
)
from exporter.core.ids import chunker_fingerprint, validate_prefix
from exporter.core.redaction import sanitize_sensitive_text
from exporter.services.backoff import (
    BackoffPolicy,
    is_retryable_http,
    retry_with_backoff,
)
from exporter.services.ckb_ruuter import (
    DOCUMENTS_FLOW_LIMIT_KB,
    EXPORT_FLOW_TIMEOUT_SECONDS,
    MAX_EXPORT_PAGE_SIZE,
    MIN_QUERY_TIMEOUT_SECONDS,
)
from exporter.services.locking import probe_lockable, warn_if_locking_is_unreliable
from exporter.services.search_indexer import SearchIndexerSecrets
from exporter.sinks.base import CredentialUnavailableError
from exporter.sinks.llm_module_contract import AGREED_TERMS, validate_collection
from exporter.stores.base import StoreError

logger = logging.getLogger(__name__)

# Service endpoints live in the shared constants.ini, never in code — the same
# file Ruuter, CronManager, cleaning and scrapper read. Compose and the chart
# mount it at /app/constants.ini (parents[2] in the container); a local run
# reads the repo root's (parents[3]). Read by load_settings() only, never via
# model_config, so a Settings() built in a test does not pick up the repo's
# real endpoints. An environment variable still overrides the file.
_CONFIG_PATH = Path(__file__).resolve()
CONSTANTS_FILES: tuple[Path, ...] = (
    _CONFIG_PATH.parents[3] / "constants.ini",
    _CONFIG_PATH.parents[2] / "constants.ini",
)

# Stable prefix so the startup echo is one grep away, and so two deployments
# can be diffed line-for-line. A15's per-run terminal line follows the same
# convention.
CONFIG_LOG_PREFIX = "content-external config"

# A16. Peak memory is EXPORT_CONCURRENCY × MAX_DOCUMENT_BYTES × ~3, and both
# factors are documented separately (F16 and E9) with their product nowhere.
# They compose: ~240 MB at the defaults, ~1 GB at F16's documented cap of 16,
# before JSON encoding inflates an llm-module request body.
#
# The factor is ~3 because a document is held as bytes, as a decoded and
# NFC-normalised string, and as its chunks, all live at once — the chunker
# needs the whole string in memory, since a recursive splitter cannot stream.
MEMORY_PER_DOCUMENT_FACTOR = 3

# Interpreter, FastAPI, boto3 and the import graph, measured generously. Not a
# per-document cost, so it is added once rather than multiplied.
MEMORY_BASE_OVERHEAD_BYTES = 192 * 1024 * 1024

# cgroup v2 first, then v1. v2 writes the literal "max" when unlimited; v1
# writes a huge sentinel (PAGE_COUNTER_MAX) that varies with kernel and page
# size, so it is compared against a threshold rather than an exact value.
_CGROUP_MEMORY_LIMIT_PATHS = (
    Path("/sys/fs/cgroup/memory.max"),
    Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),
)
_MEMORY_UNLIMITED_THRESHOLD = 1 << 62

_SET = "[set]"
_UNSET = "[unset]"

# Name-based denylist, so a credential field added by A12, H or L is redacted
# without anyone remembering this list exists.
_SECRET_NAME_PARTS = (
    "key",
    "secret",
    "token",
    "password",
    "passwd",
    "credential",
    "sas",
)

# Names that trip the denylist but are addresses, not credentials. A path in
# Vault's namespace is not a secret, and hiding it makes a misconfigured
# sidecar much harder to diagnose. This allowlist CANNOT override a SecretStr
# annotation (see _is_secret_field), so it cannot be used to unhide a real
# credential — and a test asserts that interlock holds.
_ADDRESS_NOT_CREDENTIAL = frozenset(
    {
        "vault_token_path",
        "vault_secret_path",
        "llm_module_vault_secret_path",
        "azure_search_vault_secret_path",
    }
)


class ConfigurationError(RuntimeError):
    """The environment is unusable. Always fatal — never degraded service."""


def llm_module_contract_refusal(*, allow_proposed: bool) -> str | None:
    """Why CONTENT_SINK=llm_module may not run, or None if it may.

    The startup validator and the sink factory both ask, so neither path can
    select the sink against an unagreed contract.
    """
    if AGREED_TERMS.status == "agreed" or allow_proposed:
        return None
    return (
        "CONTENT_SINK=llm_module is refused: the llm-module ingest contract "
        "(content-external/docs/llm-module-ingest-contract.md) is still "
        "PROPOSED. Open items 5 and 7 (the contract's §13 questions 2 and "
        "4) — the endpoint itself, and chunk_id keying with a filterable "
        "agency_id — are the llm-module owner's to answer, and a wrong "
        "guess at the keying fails silently. "
        "LLM_MODULE_ALLOW_PROPOSED_CONTRACT=true is for development against "
        "the stub only."
    )


# L11. The key the llm-module credential is stored under in its Vault
# secret, and the marker vault/init.sh writes before a real value exists.
LLM_MODULE_TOKEN_KEY = "token"
_VAULT_PLACEHOLDER = "REPLACE_ME"
_VAULT_TIMEOUT = (5.0, 10.0)

# F8's backoff on the Vault read, sized to ride out a Vault restart (~15s at
# most across five attempts). A blip is absorbed here, inside one document,
# so it never reaches the coordinator. An outage that outlasts it fails the
# document permanently, and F19's consecutive-permanent abort then stops the
# run — the right answer to a credential store that is down, rather than
# grinding every remaining document through this backoff in turn.
VAULT_READ_POLICY = BackoffPolicy(max_attempts=5, base_delay=1.0, max_delay=8.0)


def _read_vault_agent_token(token_path: str) -> str:
    """The token Vault Agent keeps fresh in its sink file."""
    try:
        token = Path(token_path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise CredentialUnavailableError(
            f"could not read the Vault Agent token at {token_path} "
            f"({type(exc).__name__})"
        ) from None
    if not token:
        raise CredentialUnavailableError(
            f"the Vault Agent token at {token_path} is empty"
        )
    return token


def _read_vault_kv_secret(
    settings: "Settings",
    path: str,
    *,
    policy: BackoffPolicy,
    sleep: Callable[[float], None],
) -> dict[str, object]:
    """One KV v2 secret's data, read from Vault now through the agent token.

    Retried with backoff; every failure is a CredentialUnavailableError whose
    message names the check that failed and never carries the token or the
    Vault response.
    """
    agent_token = _read_vault_agent_token(settings.vault_token_path)
    # /v1/secret/data/ is Vault's KV v2 API path for the `secret` mount, as in
    # cleaning/api/config.py; the address itself is CKB_VAULT.
    url = f"{settings.ckb_vault.rstrip('/')}/v1/secret/data/{path}"

    def get() -> requests.Response:
        response = requests.get(
            url,
            headers={"X-Vault-Token": agent_token},
            timeout=_VAULT_TIMEOUT,
            allow_redirects=False,
            verify=settings.vault_cacert or True,
        )
        response.raise_for_status()
        return response

    try:
        # A read is idempotent, so F8's rule applies as it stands: timeouts
        # included, unlike a CKB read through Ruuter.
        response = retry_with_backoff(
            get,
            describe=f"Vault read of {path}",
            policy=policy,
            is_retryable=is_retryable_http,
            sleep=sleep,
        )
        data = response.json()["data"]["data"]
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "?"
        raise CredentialUnavailableError(
            f"Vault refused the read of {path} (HTTP {status})"
        ) from None
    except requests.RequestException as exc:
        raise CredentialUnavailableError(
            f"Vault read of {path} failed ({type(exc).__name__}); is Vault up?"
        ) from None
    except OSError as exc:
        # requests raises a plain OSError for a CA bundle it cannot read.
        raise CredentialUnavailableError(
            f"Vault read of {path} failed ({type(exc).__name__}); "
            "does CKB_VAULT_CACERT name a readable CA file?"
        ) from None
    except (KeyError, TypeError, ValueError):
        raise CredentialUnavailableError(
            f"Vault secret {path} has an unexpected shape"
        ) from None
    if not isinstance(data, dict):
        raise CredentialUnavailableError(f"Vault secret {path} has an unexpected shape")
    return {str(key): value for key, value in data.items()}


def fetch_llm_module_token(
    settings: "Settings",
    *,
    policy: BackoffPolicy = VAULT_READ_POLICY,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """The llm-module bearer credential, read from Vault now (L11, H4).

    Called for every operation the llm-module sink performs and never
    cached, as cleaning/api/config.py does per task, so a credential Vault
    Agent rotates is picked up without a restart. A transient Vault failure
    is retried with backoff (VAULT_READ_POLICY); a placeholder is refused
    loudly rather than sent. Every failure is a CredentialUnavailableError
    whose message names the check that failed and never carries the token or
    the Vault response, so the sink logs it as it stands.
    """
    path = settings.llm_module_vault_secret_path.strip("/")
    if not path:
        raise CredentialUnavailableError("LLM_MODULE_VAULT_SECRET_PATH is not set")
    data = _read_vault_kv_secret(settings, path, policy=policy, sleep=sleep)
    raw = data.get(LLM_MODULE_TOKEN_KEY)
    if not isinstance(raw, str) or not raw.strip():
        raise CredentialUnavailableError(
            f"Vault secret {path} has no {LLM_MODULE_TOKEN_KEY!r} value"
        )
    if _VAULT_PLACEHOLDER in raw:
        raise CredentialUnavailableError(
            f"Vault secret {path} still holds a placeholder "
            f"({_VAULT_PLACEHOLDER}); store the real llm-module credential"
        )
    return raw.strip()


# The Azure AI Search indexer's Vault secret: which service, which indexer,
# and the admin key that may run it (a query key cannot).
AZURE_SEARCH_SECRET_KEYS = ("service_name", "indexer_name", "admin_key")

# Azure's rule for a search service name: 2-60 lowercase letters, digits and
# dashes, starting and ending with a letter or digit. It becomes a hostname
# label, so anything else must never reach a URL.
_AZURE_SEARCH_SERVICE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,58}[a-z0-9]")

# Azure's rule for an indexer name: letters, digits, dashes and underscores,
# starting with a letter or digit, at most 128 characters. It is a path
# segment, quoted anyway; this keeps a typo from becoming a 404 every run.
_AZURE_SEARCH_INDEXER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def fetch_search_indexer_secrets(
    settings: "Settings",
    *,
    policy: BackoffPolicy = VAULT_READ_POLICY,
    sleep: Callable[[float], None] = time.sleep,
) -> SearchIndexerSecrets:
    """The Azure AI Search indexer's name, service and admin key, read from
    Vault now.

    Fresh on every call and never cached, as fetch_llm_module_token is, so a
    rotated admin key is picked up without a restart. Every failure is a
    CredentialUnavailableError whose message names the check that failed and
    never carries the key or the Vault response.
    """
    path = settings.azure_search_vault_secret_path.strip("/")
    if not path:
        raise CredentialUnavailableError("AZURE_SEARCH_VAULT_SECRET_PATH is not set")
    data = _read_vault_kv_secret(settings, path, policy=policy, sleep=sleep)
    fields: dict[str, str] = {}
    for name in AZURE_SEARCH_SECRET_KEYS:
        raw = data.get(name)
        if not isinstance(raw, str) or not raw.strip():
            raise CredentialUnavailableError(
                f"Vault secret {path} has no {name!r} value"
            )
        if _VAULT_PLACEHOLDER in raw:
            raise CredentialUnavailableError(
                f"Vault secret {path} still holds a placeholder in {name!r} "
                f"({_VAULT_PLACEHOLDER}); store the real Azure AI Search values"
            )
        fields[name] = raw.strip()
    if not _AZURE_SEARCH_SERVICE_NAME.fullmatch(fields["service_name"]):
        raise CredentialUnavailableError(
            f"Vault secret {path} has an invalid 'service_name': it must be "
            "2-60 lowercase letters, digits or dashes, starting and ending "
            "with a letter or digit (the name only, not the URL)"
        )
    if not _AZURE_SEARCH_INDEXER_NAME.fullmatch(fields["indexer_name"]):
        raise CredentialUnavailableError(
            f"Vault secret {path} has an invalid 'indexer_name': it must be at "
            "most 128 letters, digits, dashes or underscores, starting with a "
            "letter or digit"
        )
    return SearchIndexerSecrets(
        service_name=fields["service_name"],
        indexer_name=fields["indexer_name"],
        admin_key=SecretStr(fields["admin_key"]),
    )


def normalise_container_path(raw: str, *, variable: str) -> str:
    """Normalise an absolute POSIX container path. Pure: no filesystem access.

    PurePosixPath/posixpath rather than Path, because these are container
    paths and the unit tests run on developer Windows machines, where
    Path("/work").is_absolute() is False.

    A fully absolute Windows path (C:/work) is accepted ONLY when this code is
    itself running on Windows, which the service never is — it ships in a
    Linux container. That keeps the filesystem-touching tests runnable on a
    developer machine without loosening anything in production, where the
    check stays strict POSIX and therefore matches the Helm-side mirror in
    charts/ckb/templates/_helpers.tpl exactly.

    Gating on the host matters: on Linux, Path("C:/work") is a RELATIVE path,
    so accepting that shape in a container would put the run lock and the
    deletion journal in a directory named "C:" under the CWD (/app, the code
    directory) instead of the mounted volume — the same silent
    non-persistence that giving content_work_dir a default would have caused.

    '..' segments are rejected rather than resolved: resolving them without
    the filesystem is unsound, and resolving them with it would make this
    function do I/O. No legitimate value contains one.
    """
    value = raw.strip()
    if not value:
        raise ValueError(f"{variable} must not be empty")
    if "\\" in value:
        raise ValueError(f"{variable} must be a POSIX path, got {value!r}")
    # is_absolute(), not .drive: "D:work" is drive-RELATIVE and must not pass.
    host_absolute = os.name == "nt" and PureWindowsPath(value).is_absolute()
    if not value.startswith("/") and not host_absolute:
        raise ValueError(f"{variable} must be an absolute path, got {value!r}")
    if ".." in PurePosixPath(value).parts:
        raise ValueError(
            f"{variable} must be normalised with no '..' segments, got {value!r}"
        )
    # posixpath.normpath preserves exactly two leading slashes (POSIX leaves
    # //foo implementation-defined). Nothing here wants that distinction.
    normalised = posixpath.normpath(value).replace("//", "/", 1)
    return normalised if normalised == "/" else normalised.rstrip("/")


def assert_not_under_scrapped_data(path: str, *, variable: str) -> None:
    """Rule 1. Refuse any path with a `scrapped-data` component.

    Component-wise, not substring: /var/lib/scrapped-data-archive is a
    different directory and is allowed; /var/lib/scrapped-data/x is not. A
    component check also catches /uploads/scrapped-data/x and
    /data/uploads/scrapped-data/x, which a startswith("/scrapped-data") check
    misses and which are exactly what a well-meaning operator would try.

    Case-insensitive, because a case variant is never a legitimate value here
    and being wrong in that direction costs nothing.
    """
    parts = [part.casefold() for part in PurePosixPath(path).parts]
    if SCRAPPED_DATA_COMPONENT in parts:
        raise ValueError(
            f"rule 1: {variable}={path!r} is inside a "
            f"'{SCRAPPED_DATA_COMPONENT}' tree. Everything written there is "
            "zipped into the Global Classifier's payload on the next hourly "
            f"run, silently. Point {variable} at this service's own durable "
            "volume (the named volume in docker-compose.yml, the PVC in the "
            "chart)."
        )


class Settings(BaseSettings):
    """Typed environment for the exporter. Frozen; built once, injected."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    # --- the destination ---------------------------------------------------
    # Declared here; the four-row validation matrix deciding which
    # combinations are legal is A12's deliverable.
    content_sink: Literal["object_store", "llm_module"] = "object_store"
    content_external_store_backend: Literal["s3", "azure_blob"] = "s3"
    content_external_prefix: str = Field(default="content", min_length=1)
    sink_failure_abort_threshold: Annotated[int, Field(ge=1)] = 25

    # --- where the manifest lives — never the destination ------------------
    # Blank is the load-bearing value, not merely the absence of one: it means
    # "inherit the object-store sink's store, bucket and prefix wholesale"
    # (D17), which is what makes the two-sink change additive for an
    # object-store deployment. See the module docstring.
    #
    # Literal rather than str so a typo (`MANIFEST_STORE_BACKEND=S3`) is a
    # startup refusal rather than a backend that resolves to nothing at first
    # commit — the failure this whole matrix exists to pull forward.
    manifest_store_backend: Literal["", "s3", "azure_blob", "local"] = ""
    manifest_store_endpoint_url: str = ""
    manifest_store_bucket: str = ""
    manifest_store_prefix: str = "content-manifests"
    # D19's dev flag. `local` puts the manifest on CONTENT_WORK_DIR, and a
    # re-provisioned volume then reads as `first_run`: the corpus is
    # republished AND every document CKB deleted while the manifest was gone
    # is permanently orphaned, because it is absent from the rows and absent
    # from the manifest, so it can never classify `deleted`. That state must
    # be reachable only by a deliberate act, never by a routine volume event.
    manifest_store_allow_local: bool = False

    # --- llm-module sink (Stage L) -----------------------------------------
    llm_module_base_url: str = ""
    # L19: the collection this deployment writes to, in every request path.
    # The PHYSICAL collection, never the retrieval alias: the cutover swap
    # and its rollback move the alias, and an exporter that followed it would
    # write into the old corpus on rollback. Part of the sink_id, so changing
    # it against an existing manifest fails the run rather than claiming
    # content the new collection does not hold (F17).
    llm_module_collection: str = ""
    # Comma-separated names LLM_MODULE_COLLECTION may never be, on top of the
    # llm-module's own contextual_chunks_* corpora: the retrieval alias, and
    # any other live collection on that deployment. Prose saying "never the
    # alias" protects nothing; startup refusing it does.
    llm_module_protected_collections: str = ""
    llm_module_ingest_schema_version: Annotated[int, Field(ge=1)] = 1
    llm_module_max_request_bytes: Annotated[int, Field(ge=1)] = 8_388_608
    llm_module_connect_timeout: Annotated[float, Field(gt=0)] = 5.0
    llm_module_read_timeout: Annotated[float, Field(gt=0)] = 120.0
    llm_module_vault_secret_path: str = ""
    # Development only. The ingest contract is PROPOSED until the llm-module
    # owner signs it off (AGREED_TERMS.status), and until then the sink is
    # refused at startup — a deployment pushing against an unagreed contract
    # is pushing against a guess, two of whose failures are silent (L4, B11).
    # This flag lets a laptop drive the stub (L15) before that.
    llm_module_allow_proposed_contract: bool = False
    # L25. The contract promises an all-or-nothing metadata merge (§8, §13
    # q3), but that promise is recorded on an assumption, and a far side that
    # answered a lone `record` 200 without applying it would leave stale
    # metadata the manifest then vouches for — never retried. So the merge
    # stays off until the deployment confirms the far side implements it;
    # off, a metadata change re-pushes the whole document, which is always
    # correct and only costs a re-embed.
    llm_module_enable_metadata_merge: bool = False
    # B11 / §13 q1. The CHUNK_PROFILE value, typed again once it has been
    # chosen from the llm-module embedder's token limit. CHUNK_PROFILE alone
    # cannot show that: compose and the chart set it for every deployment.
    llm_module_chunk_profile_confirmed: str = ""

    # --- the stale sweep (L10) ---------------------------------------------
    # Off by default: it is the first operation that deletes content no
    # deletion signal named. When on, it runs after a committed run that saw
    # the whole corpus and held nothing back (F20), on a sink that has one.
    stale_sweep_enabled: bool = False

    # --- deletion operations (Stage J) -------------------------------------
    # Both off by default, and both only ever loosen what the CLI can already
    # do by hand. Off, POST /drain_deletions runs as a dry run (J2: inspect the
    # journal for one full cycle before deleting anything), and
    # POST /reconcile_async reports drift without repairing it (J4). An HTTP
    # caller can make either less destructive, never more.
    drain_deletes_enabled: bool = False
    reconcile_repair_enabled: bool = False

    # --- this service's own durable volume ---------------------------------
    # Holds the run lock (F2) and the deferred-deletion journal, which must
    # survive a restart, plus the last-run and dead-letter records, which are
    # rebuilt if lost. It must never be under a scrapped-data tree (rule 1).
    #
    # REQUIRED, with no default, on purpose. A code default is what makes a
    # deployment that forgets to set it fail silently: the process would come
    # up writing to a path that is not the mounted volume, and nobody would
    # notice until a restart lost the deletion journal. Every deployment
    # surface sets it explicitly — docker-compose.yml and the chart both point
    # at /var/lib/content-external.
    content_work_dir: str

    # --- chunk geometry ----------------------------------------------------
    # chunk_profile is str, not Literal: CHUNK_PROFILES lives in
    # exporter/core/constants.py (B11) and is the single source of truth for
    # the preset list. A Literal here would be a second place to edit for
    # every preset change and the two would drift. _check_chunk_profile
    # validates membership against it instead.
    chunk_profile: str = Field(default=DEFAULT_CHUNK_PROFILE, min_length=1)
    require_metadata_sidecar: bool = True
    diff_on_missing_manifest: Literal["first_run", "fail"] = "first_run"
    # le=16 enforces F16's documented cap, which makes A16's memory-product
    # assertion a second line of defence rather than the only one.
    export_concurrency: Annotated[int, Field(ge=1, le=16)] = 4
    bootstrap_checkpoint_every: Annotated[int, Field(ge=1)] = 250
    max_document_bytes: Annotated[int, Field(ge=1)] = 20_971_520
    # Capped by the five-digit ordinal in a chunk's blob key (B6): one more
    # chunk than that and the key grows a digit and stops sorting in order.
    max_chunks_per_document: Annotated[int, Field(ge=1, le=MAX_CHUNK_ORDINAL + 1)] = (
        5_000
    )

    # --- CKB ---------------------------------------------------------------
    # CKB's internal Ruuter, from constants.ini (CKB_RUUTER_INTERNAL, which
    # ends in the project layer, /ckb). The only way this service reaches
    # CKB's database: the export timer (services/export_schedule.py) calls
    # pipeline/content-export-status and pipeline/content-export, and every
    # read goes through the content-external/* flows (services/ckb_ruuter.py).
    # No default: an endpoint is deployment configuration, never code.
    # load_settings() refuses to start without it.
    ckb_ruuter_internal: str = ""
    # Sent to Ruuter-internal in the x-ruuter-service-key header on every
    # call above. Comes from the deployment (constants.ini or the
    # environment), never from the repo. Empty sends no header.
    content_external_service_key: SecretStr = SecretStr("")
    # Key of Ruuter-internal, the only service that calls this one. Checked
    # on every endpoint except /health (exporter/api/service_keys.py). Same
    # source; empty lets no one in.
    ckb_ruuter_internal_service_key: SecretStr = SecretStr("")
    # Seconds between scheduled exports while the chatbot's LLM module toggle
    # is OFF; the first fires as soon as it is switched OFF. At least a
    # minute: a quiet tick is cheap, but each one is a Ruuter call, a gate
    # query and an export child.
    export_schedule_interval_seconds: Annotated[int, Field(ge=60)] = 3_600
    # Seconds between reads of the toggle. The chatbot never tells CKB that
    # the toggle changed, so this is how long a switch to OFF can take to
    # start an export. Each poll is one gate query on the chatbot database.
    export_schedule_poll_seconds: Annotated[int, Field(ge=60)] = 300
    # Read timeout, in seconds, for the watermark and every document page.
    # Must stay ABOVE the content-external/export-* flows' step `timeout:`
    # (EXPORT_FLOW_TIMEOUT_SECONDS), so Ruuter always answers (with a 500 that
    # is never retried) before this gives up; _check_query_timeout refuses
    # anything below MIN_QUERY_TIMEOUT_SECONDS. A timed-out query keeps
    # running in Postgres, so lower EXPORT_PAGE_SIZE rather than raising
    # either.
    ckb_query_timeout: Annotated[float, Field(gt=0)] = 35.0
    # Rows per document page. Capped by _check_export_page_size, because the
    # export-documents flow buffers at most DOCUMENTS_FLOW_LIMIT_KB of a page.
    export_page_size: Annotated[int, Field(ge=1)] = 1_000

    # --- reading CKB's own bucket — read-only credentials -------------------
    s3_endpoint_url: str = ""
    s3_bucket_name: str = ""
    aws_access_key_id: SecretStr = SecretStr("")
    aws_secret_access_key: SecretStr = SecretStr("")
    # No default, like the rest of this block: compose and the chart supply
    # AWS_REGION (sourceBucket.region), and the first read refuses without it.
    aws_region: str = ""
    ckb_s3_connect_timeout: Annotated[float, Field(gt=0)] = 5.0
    ckb_s3_read_timeout: Annotated[float, Field(gt=0)] = 60.0

    # --- the external destination — a DIFFERENT bucket and credentials ------
    # Not required at startup: nothing builds the destination store until a
    # run does, and stores/factory.py refuses there, naming every missing
    # variable. The credentials are passed to boto3 explicitly so it can never
    # fall back to its default chain — which would find AWS_ACCESS_KEY_ID
    # above, CKB's own read-only keys, and write with them (rule 6).
    external_s3_endpoint_url: str = ""
    external_s3_bucket_name: str = ""
    external_s3_access_key_id: SecretStr = SecretStr("")
    external_s3_secret_access_key: SecretStr = SecretStr("")
    # SigV4 needs a region to sign with; S3-compatible stores ignore its value.
    # No default, like the rest of this block: compose and the chart
    # (externalStore.region) supply it, and an s3 destination or manifest
    # store refuses without it.
    external_s3_region: str = ""
    # D11. Declared, never probed: a store whose DeleteObjects is missing or
    # partial sets this false and gets per-key deletes with the same outcome.
    external_s3_supports_batch_delete: bool = True

    # --- Vault -------------------------------------------------------------
    # No default for vault_secret_path: the documented value names the Azure
    # path, which only an azure_blob store reads. A default that is wrong for
    # the s3 and llm_module deployments is worse than no default. The Azure
    # value is in content-external/README.md instead. azure_storage_container
    # has none for the same reason: an Azure deployment that forgets it is
    # refused by name at the first run instead of writing to a guessed
    # container.
    #
    # ckb_vault is Vault's address, from constants.ini (CKB_VAULT), as in
    # cleaning. No default; load_settings() requires it whenever this
    # configuration reads Vault (vault_is_required).
    ckb_vault: str = ""
    vault_token_path: str = "/agent/out/token"
    vault_secret_path: str = ""
    azure_storage_container: str = ""
    # CA file for a Vault with TLS (VAULT_CACERT, as the Vault agents read it).
    # Empty: the system's CA store.
    vault_cacert: str = ""

    # --- the Azure AI Search indexer ---------------------------------------
    # Set, a run that changed the Azure container asks the indexer over it to
    # run (services/search_indexer.py). Empty, the feature is off. The secret
    # at this Vault path holds service_name, indexer_name and admin_key; the
    # address is AZURE_SEARCH_ENDPOINT, from constants.ini, a template whose
    # {service_name} is filled from the secret. No default for either: an
    # endpoint is deployment configuration, never code, and the repo's
    # constants.ini ships it empty (Helm: contentExternal.azure.searchEndpoint).
    azure_search_vault_secret_path: str = ""
    azure_search_endpoint: str = ""

    @field_validator("external_s3_endpoint_url")
    @classmethod
    def _validate_external_s3_endpoint(cls, value: str) -> str:
        # A destination can be configured later. Keep the exact URL for boto3
        # and the same-bucket guard, without HttpUrl's slash normalisation.
        if not value:
            return value
        error = "EXTERNAL_S3_ENDPOINT_URL must be a valid https:// URL"
        if not re.match(r"https://[^/\\?#\s]", value) or value != value.strip():
            raise ValueError(error)
        try:
            HttpUrl(value)
        except ValidationError:
            raise ValueError(error) from None
        return value

    @field_validator("content_work_dir")
    @classmethod
    def _check_work_dir(cls, value: str) -> str:
        normalised = normalise_container_path(value, variable="CONTENT_WORK_DIR")
        assert_not_under_scrapped_data(normalised, variable="CONTENT_WORK_DIR")
        return normalised

    @field_validator("content_external_prefix", "manifest_store_prefix")
    @classmethod
    def _check_key_prefix(cls, value: str) -> str:
        """The key builders refuse a malformed prefix ("content/", "a//b",
        "../x"); refusing it here makes that a startup error, not a failure
        at the first key a run builds."""
        return validate_prefix(value)

    @field_validator("chunk_profile")
    @classmethod
    def _check_chunk_profile(cls, value: str) -> str:
        """B11. A preset name, matched exactly — `Compact` is a typo, and a
        typo is a startup refusal, the same as on the Literal fields."""
        if value not in CHUNK_PROFILES:
            raise ValueError(
                f"CHUNK_PROFILE={value!r} is not a known preset. Valid: "
                f"{', '.join(sorted(CHUNK_PROFILES))}. Geometry is a reviewed "
                "row in exporter/core/constants.py CHUNK_PROFILES, never four "
                "separate settings — add a preset there if none fits."
            )
        return value

    @field_validator("ckb_query_timeout")
    @classmethod
    def _check_query_timeout(cls, value: float) -> float:
        """Refused below the flows' step timeout plus a margin. Lower, and
        the exporter gives up on a query Ruuter is still waiting for: a read
        timeout, never retried, with the query left running in Postgres for
        the next run to stack on."""
        if value < MIN_QUERY_TIMEOUT_SECONDS:
            raise ValueError(
                f"CKB_QUERY_TIMEOUT={value:g} is below {MIN_QUERY_TIMEOUT_SECONDS:g} "
                "s. It must exceed the content-external/export-* flows' step "
                f"timeout ({EXPORT_FLOW_TIMEOUT_SECONDS:g} s, "
                "DSL/Ruuter.internal/ckb/GET/content-external/) so Ruuter "
                "answers first; otherwise a slow query is abandoned while still "
                "running in Postgres. To make pages faster, lower "
                "EXPORT_PAGE_SIZE instead."
            )
        return value

    @field_validator("export_page_size")
    @classmethod
    def _check_export_page_size(cls, value: int) -> int:
        """Refused above what the export-documents flow can buffer. Larger,
        and every page fails with a Ruuter 500 on every run."""
        if value > MAX_EXPORT_PAGE_SIZE:
            raise ValueError(
                f"EXPORT_PAGE_SIZE={value} is above {MAX_EXPORT_PAGE_SIZE}. The "
                "content-external/export-documents flow buffers at most "
                f"{DOCUMENTS_FLOW_LIMIT_KB} KB of a page (its step `limit:`), "
                "and a 1,000-row page is ~0.81 MB; a larger page fails every "
                "run with HTTP 500. Raise the flow's `limit:` and "
                "MAX_EXPORT_PAGE_SIZE together to go higher."
            )
        return value

    # ----------------------------------------------------------------------
    # A12 — the startup validation matrix.
    #
    # Four combinations must fail HERE rather than at first commit. The reason
    # is specific and not general tidiness: a run that discovers a missing
    # manifest store after pushing 2,000 documents has published them with no
    # record of having done so, which is indistinguishable from never having
    # run. Every message names the variable to set, because the person reading
    # it is looking at a crashed container and not at the design document.
    #
    # mode="after" runs in definition order on the constructed model. Nothing
    # here mutates, which is what makes it compatible with frozen=True.
    # ----------------------------------------------------------------------

    @model_validator(mode="after")
    def _check_manifest_store_for_llm_module(self) -> "Settings":
        """Matrix row 2: `llm_module` with no manifest store refuses to start.

        The llm-module is an HTTP API with nowhere to PUT a manifest, and the
        manifest cannot be delegated to it: it would make a failed push
        indistinguishable from a successful one, which is the single property
        this design's correctness rests on.
        """
        if self.content_sink == "llm_module" and not self.manifest_store_backend:
            raise ValueError(
                "CONTENT_SINK=llm_module requires MANIFEST_STORE_BACKEND to be "
                "set (s3 or azure_blob). That sink is an HTTP API and has "
                "nowhere to hold manifest.json, so the manifest store cannot "
                "be inherited from it the way an object-store deployment "
                "inherits its own store. Set MANIFEST_STORE_BACKEND plus "
                "MANIFEST_STORE_BUCKET (and MANIFEST_STORE_ENDPOINT_URL for "
                "s3) — a dedicated bucket or prefix on the S3-compatible "
                "endpoint CKB already runs is the obvious choice."
            )
        return self

    @model_validator(mode="after")
    def _check_manifest_store_is_complete(self) -> "Settings":
        """An explicitly-set manifest store must be usable.

        Not a row of the documented matrix, but implied by it: without this,
        `MANIFEST_STORE_BACKEND=s3` alone satisfies row 2 while naming a store
        that cannot be addressed, and the refusal lands at first commit after
        all — exactly what the matrix exists to prevent.

        `local` needs nothing: it resolves to CONTENT_WORK_DIR, which is
        already required and already asserted.

        D18: an explicit `s3` store authenticates with the EXTERNAL_S3_* keys
        — on an llm_module deployment there is no object-store destination,
        so those keys are the manifest store's. They are checked here, at
        startup, unlike the inherited case, where the destination store's
        own keys are checked when a run first builds it: an explicit
        manifest store is required configuration, and a missing key found at
        first commit is a corpus published with no record.
        """
        if not self.manifest_store_backend or self.manifest_store_backend == "local":
            return self
        missing = []
        if not self.manifest_store_bucket:
            missing.append("MANIFEST_STORE_BUCKET")
        if self.manifest_store_backend == "s3":
            if not self.manifest_store_endpoint_url:
                missing.append("MANIFEST_STORE_ENDPOINT_URL")
            if not self.external_s3_access_key_id.get_secret_value():
                missing.append("EXTERNAL_S3_ACCESS_KEY_ID")
            if not self.external_s3_secret_access_key.get_secret_value():
                missing.append("EXTERNAL_S3_SECRET_ACCESS_KEY")
            if not self.external_s3_region:
                missing.append("EXTERNAL_S3_REGION")
        if self.manifest_store_backend == "azure_blob" and not self.vault_secret_path:
            missing.append("VAULT_SECRET_PATH")
        if missing:
            raise ValueError(
                f"MANIFEST_STORE_BACKEND={self.manifest_store_backend} is set "
                f"but {' and '.join(missing)} "
                f"{'are' if len(missing) > 1 else 'is'} empty. A manifest "
                "store that cannot be addressed is worse than none: the run "
                "would publish documents and then fail to record that it had."
                " (An s3 manifest store authenticates with the EXTERNAL_S3_* "
                "keys, never CKB's own AWS_* keys.)"
            )
        if (
            self.manifest_store_backend == "s3"
            and self.manifest_store_bucket == self.s3_bucket_name
            and self.manifest_store_endpoint_url.rstrip("/")
            == self.s3_endpoint_url.rstrip("/")
        ):
            # Rule 1's bucket-level twin, as stores/factory.py applies it to
            # the destination: CKB's own bucket holds the scraped tree.
            raise ValueError(
                f"MANIFEST_STORE_BUCKET={self.manifest_store_bucket!r} on "
                "MANIFEST_STORE_ENDPOINT_URL is CKB's own bucket (S3_BUCKET_NAME "
                "on S3_ENDPOINT_URL). The manifest store must be a different "
                "bucket."
            )
        return self

    @model_validator(mode="after")
    def _check_local_manifest_store_is_dev_only(self) -> "Settings":
        """Matrix row 4: `local` is refused without the explicit dev flag.

        D19. A filesystem manifest is fine for local work and dangerous in a
        deployment, and the danger is not that it is lost — it is what being
        lost *looks like*.
        """
        if (
            self.manifest_store_backend == "local"
            and not self.manifest_store_allow_local
        ):
            raise ValueError(
                "MANIFEST_STORE_BACKEND=local is development only and "
                "requires MANIFEST_STORE_ALLOW_LOCAL=true. A filesystem "
                "manifest on CONTENT_WORK_DIR means a re-provisioned volume "
                "reads as a first run: the entire corpus is republished, and "
                "every document CKB deleted while the manifest was gone is "
                "permanently orphaned — absent from the rows and absent from "
                "the manifest, it can never classify as deleted. That must be "
                "reachable by a deliberate act, never by a routine volume "
                "event. For any real deployment set an object store instead."
            )
        return self

    @model_validator(mode="after")
    def _check_llm_module_endpoint_and_credential(self) -> "Settings":
        """Matrix row 3: `llm_module` needs a base URL, a collection and a
        credential path.

        TLS is required and certificate verification is never disabled, so an
        `http://` base URL is refused here rather than discovered when the
        first document leaves the cluster — the push body IS Estonian
        government document text (L14). The collection must be a new one,
        never the llm-module's existing corpus (L19).
        """
        if self.content_sink != "llm_module":
            return self
        missing = []
        if not self.llm_module_base_url:
            missing.append("LLM_MODULE_BASE_URL")
        if not self.llm_module_collection:
            missing.append("LLM_MODULE_COLLECTION")
        if not self.llm_module_vault_secret_path:
            missing.append("LLM_MODULE_VAULT_SECRET_PATH")
        if missing:
            raise ValueError(
                "CONTENT_SINK=llm_module requires "
                f"{' and '.join(missing)} to be set. Without "
                "a base URL there is nowhere to push; without a collection "
                "there is no telling the new corpus from the live one; without "
                "a Vault secret path there is no credential, and the run would "
                "report `failed` every hour with the reason only in stdout."
            )
        validate_collection(
            self.llm_module_collection, self.protected_llm_module_collections
        )
        if not self.llm_module_base_url.startswith("https://"):
            raise ValueError(
                "LLM_MODULE_BASE_URL must use https://, got "
                f"{sanitize_sensitive_text(self.llm_module_base_url)!r}. The "
                "request body carries Estonian government document text and "
                "the llm-module is outside bykstack, so TLS is required and "
                "certificate verification is never disabled."
            )
        return self

    @model_validator(mode="after")
    def _check_llm_module_chunk_profile_is_pinned(self) -> "Settings":
        """B11: `llm_module` refuses a chunk profile nobody chose for it.

        On that sink the llm-module embeds our chunks and no longer chunks
        itself, so the profile is the geometry of the corpus the assistant
        answers from, and it has to fit their embedder's token budget. A
        chunk that does not fit is truncated with no error and no log line.
        So the profile is pinned per deployment alongside the sink, never
        inherited from a default chosen for a different destination.

        Setting CHUNK_PROFILE is not enough to show that: compose and the
        chart set it for every deployment, object-store ones included. So the
        deployment also names the profile in
        LLM_MODULE_CHUNK_PROFILE_CONFIRMED, which nothing sets by default and
        which stops matching the moment CHUNK_PROFILE changes without it.

        Last of the matrix rows, so a missing variable above reports first.
        """
        if self.content_sink != "llm_module":
            return self
        if "chunk_profile" not in self.model_fields_set:
            raise ValueError(
                "CONTENT_SINK=llm_module requires CHUNK_PROFILE to be set "
                f"explicitly ({', '.join(sorted(CHUNK_PROFILES))}). On this "
                "sink the llm-module embeds our chunks, so the profile must be "
                "chosen from its embedder's token budget: a chunk larger than "
                "that budget is silently truncated, with no error and no log "
                "line. Changing it later re-chunks and re-embeds the whole "
                "corpus, so choose it deliberately."
            )
        if self.llm_module_chunk_profile_confirmed != self.chunk_profile:
            raise ValueError(
                "CONTENT_SINK=llm_module requires "
                f"LLM_MODULE_CHUNK_PROFILE_CONFIRMED={self.chunk_profile}, "
                "naming the CHUNK_PROFILE in force, got "
                f"{self.llm_module_chunk_profile_confirmed or '(unset)'!r}. Set "
                "it once the profile has been checked against the llm-module "
                "embedder's token limit (the contract's §13 question 1): a "
                "chunk larger than that limit is silently truncated, with no "
                "error and no log line. CHUNK_PROFILE on its own does not show "
                "that, because compose and the chart set it for every "
                "deployment."
            )
        return self

    @model_validator(mode="after")
    def _check_llm_module_merge_is_promised(self) -> "Settings":
        """L25: the merge opt-in needs the contract's promise behind it."""
        if (
            self.content_sink == "llm_module"
            and self.llm_module_enable_metadata_merge
            and not AGREED_TERMS.supports_metadata_only_merge
        ):
            raise ValueError(
                "LLM_MODULE_ENABLE_METADATA_MERGE=true, but the ingest contract "
                "does not promise an all-or-nothing metadata merge (§8, §13 "
                "question 3). Leave it unset: a metadata change then re-pushes "
                "the whole document."
            )
        return self

    @model_validator(mode="after")
    def _check_llm_module_contract_is_agreed(self) -> "Settings":
        """`llm_module` is refused while the ingest contract is PROPOSED.

        After the matrix rows, so a deployment missing a variable hears about
        the variable first.
        """
        if self.content_sink == "llm_module":
            refusal = llm_module_contract_refusal(
                allow_proposed=self.llm_module_allow_proposed_contract
            )
            if refusal is not None:
                raise ValueError(refusal)
        return self

    @model_validator(mode="after")
    def _check_search_indexer_destination(self) -> "Settings":
        """The indexer trigger needs an Azure Blob destination.

        An Azure AI Search blob indexer reads an Azure container and nothing
        else, so with any other destination the trigger would run an indexer
        over content this service never writes.
        """
        if not self.search_indexer_enabled:
            return self
        if (
            self.content_sink != "object_store"
            or self.content_external_store_backend != "azure_blob"
        ):
            raise ValueError(
                "AZURE_SEARCH_VAULT_SECRET_PATH is set, but the destination is "
                f"CONTENT_SINK={self.content_sink} with "
                f"CONTENT_EXTERNAL_STORE_BACKEND={self.content_external_store_backend}."
                " The Azure AI Search indexer trigger needs CONTENT_SINK="
                "object_store and CONTENT_EXTERNAL_STORE_BACKEND=azure_blob: the "
                "indexer reads the Azure container. Unset it otherwise."
            )
        return self

    @property
    def search_indexer_enabled(self) -> bool:
        """Whether a run that changed the container triggers the indexer."""
        return bool(self.azure_search_vault_secret_path.strip("/ "))

    @property
    def resolved_chunk_profile(self) -> ChunkProfile:
        """The geometry CHUNK_PROFILE names. The one place a name becomes
        four numbers — build the Chunker and the fingerprint from this."""
        return CHUNK_PROFILES[self.chunk_profile]

    @property
    def work_dir_path(self) -> Path:
        """The work dir as a real Path, for the components that do I/O."""
        return Path(self.content_work_dir)

    # ----------------------------------------------------------------------
    # A12 — manifest-store resolution (D16, D17).
    #
    # Read these, never the raw MANIFEST_STORE_* fields, anywhere that builds
    # the manifest store. Inheritance is all-or-nothing and the module
    # docstring says why; splitting it field-by-field would silently relocate
    # an object-store deployment's manifest and break verification 20.
    # ----------------------------------------------------------------------

    @property
    def protected_llm_module_collections(self) -> frozenset[str]:
        """LLM_MODULE_PROTECTED_COLLECTIONS as names, blanks dropped."""
        return frozenset(
            name.strip()
            for name in self.llm_module_protected_collections.split(",")
            if name.strip()
        )

    @property
    def sink_id(self) -> str:
        """The destination's identity, as the manifest records it (F17).

        The one place it is spelled, so the factory, the run line, the error
        line and /health can never disagree. For `llm_module` it carries the
        collection (L19): a different collection holds different content, so
        a manifest written for one must never be diffed against another.
        Bucket, endpoint and base URL stay out — moving the same content to a
        new address is not a change of destination.
        """
        if self.content_sink == "llm_module":
            return f"llm_module:{self.llm_module_collection}"
        return self.content_sink

    @property
    def vault_is_required(self) -> bool:
        """Whether this configuration reads Vault: an Azure Blob store (the
        destination or the manifest store), the llm-module sink's token, or
        the Azure AI Search indexer's key."""
        return (
            self.content_external_store_backend == "azure_blob"
            or self.manifest_store_backend == "azure_blob"
            or self.content_sink == "llm_module"
            or self.search_indexer_enabled
        )

    @property
    def manifest_store_is_inherited(self) -> bool:
        """True when the manifest store IS the object-store sink's own store.

        Only reachable on the object-store sink: an empty backend is refused
        for `llm_module` by _check_manifest_store_for_llm_module, so this
        needs no sink branch of its own.
        """
        return not self.manifest_store_backend

    @property
    def resolved_manifest_store_backend(self) -> str:
        if self.manifest_store_is_inherited:
            return self.content_external_store_backend
        return self.manifest_store_backend

    @property
    def resolved_manifest_store_endpoint_url(self) -> str:
        if self.manifest_store_is_inherited:
            return self.external_s3_endpoint_url
        return self.manifest_store_endpoint_url

    @property
    def resolved_manifest_store_bucket(self) -> str:
        """The bucket (s3) or container (azure_blob) holding manifest.json."""
        if not self.manifest_store_is_inherited:
            return self.manifest_store_bucket
        if self.content_external_store_backend == "azure_blob":
            return self.azure_storage_container
        return self.external_s3_bucket_name

    @property
    def resolved_manifest_store_prefix(self) -> str:
        """CONTENT_EXTERNAL_PREFIX when inherited — NOT MANIFEST_STORE_PREFIX.

        This is the clause verification 20 turns on. See the module docstring:
        `content-manifests` is a recommendation for an llm_module deployment,
        not a default that may relocate an object-store deployment's manifest.
        """
        if self.manifest_store_is_inherited:
            return self.content_external_prefix
        return self.manifest_store_prefix


def load_settings(constants_files: Sequence[Path] | None = None) -> Settings:
    """Build Settings from the environment and constants.ini, or die.

    Endpoints come from constants.ini (CONSTANTS_FILES); everything else from
    the environment, which also overrides the file. `constants_files` exists
    so the tests can point at a temporary file. Nothing in the service passes
    it.

    A pydantic ValidationError echoes the offending input value, and some of
    these fields are URLs that can legitimately carry userinfo, so the message
    is sanitised before it reaches a log or a crash trace. `from None` rather
    than `from exc`: chaining would re-print the unsanitised ValidationError
    in the traceback.
    """
    files = tuple(CONSTANTS_FILES if constants_files is None else constants_files)
    try:
        settings = Settings(_env_file=files)  # pyright: ignore[reportCallIssue]
    except ValidationError as exc:
        raise ConfigurationError(
            "content-external configuration is invalid:\n"
            + sanitize_sensitive_text(str(exc))
        ) from None
    assert_endpoints_configured(settings)
    return settings


def _endpoint_problem(name: str, value: str, *, https_only: bool = False) -> str | None:
    if not value.strip():
        return f"{name} is empty"
    if https_only and not value.startswith("https://"):
        # This endpoint is sent an admin credential in a header: a mistyped
        # http:// would send it in the clear before the server could refuse.
        return (
            f"{name} must be an https:// URL (it is sent an admin key), got "
            f"{sanitize_sensitive_text(value)!r}"
        )
    if not value.startswith(("http://", "https://")):
        return (
            f"{name} must be an http(s):// URL, got {sanitize_sensitive_text(value)!r}"
        )
    return None


def assert_endpoints_configured(settings: Settings) -> None:
    """Refuse to start without the endpoints this configuration needs.

    No endpoint has a default in code, so an empty one means constants.ini
    was not mounted, or does not define it. CKB_RUUTER_INTERNAL is always
    needed: it is the only way this service reaches CKB. CKB_VAULT only when
    something reads Vault (Settings.vault_is_required), and
    AZURE_SEARCH_ENDPOINT only when the indexer trigger is on, and then only
    over https, because it is sent the search service's admin key.
    """
    problems = [_endpoint_problem("CKB_RUUTER_INTERNAL", settings.ckb_ruuter_internal)]
    if settings.vault_is_required:
        problems.append(_endpoint_problem("CKB_VAULT", settings.ckb_vault))
    if settings.search_indexer_enabled:
        problems.append(
            _endpoint_problem(
                "AZURE_SEARCH_ENDPOINT",
                settings.azure_search_endpoint,
                https_only=True,
            )
        )
    found = [problem for problem in problems if problem]
    if found:
        raise ConfigurationError(
            f"{'; '.join(found)}. Endpoints are never defaults in code: set "
            "them in constants.ini, which compose and the chart mount at "
            "/app/constants.ini (or as an environment variable of the same "
            "name)."
        )


# Bounded so an unresponsive Vault fails the run instead of holding its lock.
_VAULT_TIMEOUT_SECONDS = 10
AzureCredentialKind = Literal["account_key", "sas_token", "service_principal"]
_AZURE_CREDENTIAL_FIELDS: tuple[AzureCredentialKind, ...] = ("account_key", "sas_token")
_AZURE_SERVICE_PRINCIPAL_FIELDS = ("tenant_id", "client_id", "client_secret")


@dataclass(frozen=True)
class AzureBlobSecrets:
    account_url: str
    credential: SecretStr
    credential_kind: AzureCredentialKind
    tenant_id: str = dataclass_field(default="", repr=False)
    client_id: str = dataclass_field(default="", repr=False)
    client_secret: SecretStr = dataclass_field(default=SecretStr(""), repr=False)


def get_vault_secrets(settings: Settings) -> AzureBlobSecrets:
    """Fetch the Azure Blob credential from Vault, fresh on every call.

    The token file is re-read each time and nothing is cached, so a token the
    Vault Agent has rotated is always the one used. The secret holds
    `account_url` plus exactly one of `account_key`, `sas_token`, or a
    service principal (`tenant_id`, `client_id`, and `client_secret`).
    Connection strings are not supported.

    ConfigurationError for what fails identically every run; StoreError
    otherwise, permanent unless retrying can help. No message carries the
    token, a secret value or the Vault response body.
    """
    path = settings.vault_secret_path
    if not path:
        raise ConfigurationError(
            "VAULT_SECRET_PATH is empty; the Azure Blob backend reads its "
            "credential from Vault"
        )
    try:
        token = _read_vault_agent_token(settings.vault_token_path)
    except CredentialUnavailableError as exc:
        # A missing or empty token file fails every run alike, so this
        # contract reports it as configuration, not as a credential outage.
        raise ConfigurationError(sanitize_sensitive_text(str(exc))) from None
    try:
        response = requests.get(
            f"{settings.ckb_vault.rstrip('/')}/v1/secret/data/{path}",
            headers={"X-Vault-Token": token},
            timeout=_VAULT_TIMEOUT_SECONDS,
            verify=settings.vault_cacert or True,
        )
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise StoreError(
            sanitize_sensitive_text(f"Vault request for {path} failed: {exc}")
        ) from exc
    except requests.RequestException as exc:
        # A broken response (e.g. ChunkedEncodingError) may pass on a retry;
        # a malformed URL (the ValueError subclasses) will not.
        raise StoreError(
            sanitize_sensitive_text(f"Vault request for {path} failed: {exc}"),
            permanent=isinstance(exc, ValueError),
        ) from exc
    except OSError as exc:
        # requests raises a plain OSError for a CA bundle it cannot read.
        raise ConfigurationError(
            sanitize_sensitive_text(
                f"Vault request for {path} could not be made ({exc}): "
                "check CKB_VAULT and CKB_VAULT_CACERT"
            )
        ) from None

    status = response.status_code
    if status in (403, 404):
        raise ConfigurationError(
            sanitize_sensitive_text(
                f"Vault returned HTTP {status} for {path}: the secret is missing "
                "or content-external-policy does not grant read on it"
            )
        )
    if status >= 400:
        raise StoreError(
            sanitize_sensitive_text(f"Vault returned HTTP {status} for {path}"),
            permanent=status != 429 and status < 500,
        )

    try:
        data = response.json()["data"]["data"]
    except (ValueError, KeyError, TypeError):
        data = None
    if not isinstance(data, dict):
        raise StoreError(
            sanitize_sensitive_text(f"Vault response for {path} is not a KV v2 secret"),
            permanent=True,
        )

    fields = {
        name: value.strip()
        for name, value in data.items()
        if isinstance(value, str) and value.strip()
    }
    kinds: list[AzureCredentialKind] = [
        name for name in _AZURE_CREDENTIAL_FIELDS if name in fields
    ]
    missing_principal = [
        name for name in _AZURE_SERVICE_PRINCIPAL_FIELDS if name not in fields
    ]
    if len(missing_principal) < len(_AZURE_SERVICE_PRINCIPAL_FIELDS):
        kinds.append("service_principal")
    problem = None
    if "account_url" not in fields:
        problem = "account_url is missing or blank"
    elif "service_principal" in kinds and missing_principal:
        problem = f"a service principal is missing {', '.join(missing_principal)}"
    elif len(kinds) != 1:
        problem = (
            "it must hold exactly one of account_key, sas_token, or "
            "tenant_id + client_id + client_secret"
        )
    elif any(_VAULT_PLACEHOLDER in value for value in fields.values()):
        problem = f"it still holds {_VAULT_PLACEHOLDER} placeholder values"
    elif "?" in fields["account_url"]:
        problem = "account_url has a query string; put a SAS in sas_token"
    if problem:
        raise ConfigurationError(
            sanitize_sensitive_text(f"Vault secret {path} is unusable: {problem}")
        )
    return AzureBlobSecrets(
        account_url=fields["account_url"],
        credential=SecretStr(fields.get(kinds[0], "")),
        credential_kind=kinds[0],
        tenant_id=fields.get("tenant_id", ""),
        client_id=fields.get("client_id", ""),
        client_secret=SecretStr(fields.get("client_secret", "")),
    )


def assert_work_dir_usable(settings: Settings) -> Path:
    """Create the work dir if absent, re-apply rule 1 to its REAL path, and
    prove it is writable.

    Deliberately NOT a field validator: a validator that touches the
    filesystem makes every unit test need a real directory, and fails outright
    on Windows, where "/var/lib/content-external" is not an absolute path.

    Resolving is what closes the symlink hole. CONTENT_WORK_DIR=/work reads
    clean against the pure predicate, but /work -> /scrapped-data/work is rule
    1 violated, and only the realpath can tell the difference. Running the
    identical predicate in both places is what makes the check hard to bypass.

    A14 replaced the original write probe with an exclusive-flock self-test
    rather than adding a second, weaker check beside it. The lock probe
    subsumes the write probe — creating the lock file proves the directory is
    writable — and additionally proves the mechanism F2's whole-run lock
    depends on actually works on this volume. A volume that cannot lock turns
    into a refusal to start instead of a concurrency bug found months later.
    """
    path = settings.work_dir_path
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigurationError(
            f"CONTENT_WORK_DIR={settings.content_work_dir} could not be created: {exc}"
        ) from exc

    real = path.resolve()
    try:
        assert_not_under_scrapped_data(
            real.as_posix(), variable="CONTENT_WORK_DIR (resolved)"
        )
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc

    # Emitted before the probe, not after: if the probe then fails, the
    # filesystem type is the most useful thing in the log.
    warn_if_locking_is_unreliable(real)

    try:
        probe_lockable(real)
    except OSError as exc:
        raise ConfigurationError(
            f"CONTENT_WORK_DIR={settings.content_work_dir} is not usable as a "
            f"lock directory: {exc} It holds the run lock and the deferred-"
            "deletion journal, and that lock is the only thing preventing an "
            "export and a drain from overlapping — a drain deleting a key an "
            "export just re-published. Point it at a writable, block or "
            "local-backed volume."
        ) from exc
    return real


def _as_mib(value: int) -> str:
    """Bytes as whole MiB, for messages a human has to act on."""
    return f"{value / (1024 * 1024):.0f} MiB"


def read_container_memory_limit_bytes(
    candidates: Sequence[Path] | None = None,
) -> int | None:
    """This container's memory limit, or None when there isn't one to read.

    None means "could not determine", which is deliberately not the same as
    "unlimited" at the call site: both skip the assertion, but only one of
    them is worth a log line.

    `candidates` exists so the tests can point at temp files. Nothing in the
    service passes it.
    """
    for path in candidates if candidates is not None else _CGROUP_MEMORY_LIMIT_PATHS:
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        # cgroup v2's unlimited value.
        if raw == "max":
            return None
        try:
            limit = int(raw)
        except ValueError:
            continue
        # cgroup v1's unlimited sentinel, and a guard against a nonsense 0.
        if limit <= 0 or limit >= _MEMORY_UNLIMITED_THRESHOLD:
            return None
        return limit
    return None


def memory_budget_bytes(settings: Settings) -> int:
    """Worst-case peak memory for a run at this configuration.

    The product the plan documents in two places and multiplies in none.
    """
    return (
        settings.export_concurrency
        * settings.max_document_bytes
        * MEMORY_PER_DOCUMENT_FACTOR
        + MEMORY_BASE_OVERHEAD_BYTES
    )


def assert_memory_budget(
    settings: Settings, candidates: Sequence[Path] | None = None
) -> None:
    """Refuse to start when the configured concurrency cannot fit the limit.

    A refusal to start beats an hourly OOM, and the reason is specific: an
    OOMKill on an INCREMENTAL run never converges. Checkpointing is
    first-run-only by design (F15), so the run dies at the same document every
    hour, committing nothing, forever — and F19's systemic-failure abort does
    not catch it, because an OOMKill is not a sink failure.

    An unreadable limit is a warning, never a refusal. Running outside a
    container, or on a host whose cgroup layout this does not recognise, is
    normal for a developer and must not be fatal.
    """
    budget = memory_budget_bytes(settings)
    limit = read_container_memory_limit_bytes(candidates)

    if limit is None:
        logger.warning(
            "%s could not read this container's memory limit, so the "
            "EXPORT_CONCURRENCY x MAX_DOCUMENT_BYTES budget (%s) is "
            "unverified. Size resources.limits.memory from it plus headroom.",
            CONFIG_LOG_PREFIX,
            _as_mib(budget),
        )
        return

    if budget <= limit:
        logger.info(
            "%s memory budget %s within container limit %s "
            "(EXPORT_CONCURRENCY=%d x MAX_DOCUMENT_BYTES=%d x %d + overhead)",
            CONFIG_LOG_PREFIX,
            _as_mib(budget),
            _as_mib(limit),
            settings.export_concurrency,
            settings.max_document_bytes,
            MEMORY_PER_DOCUMENT_FACTOR,
        )
        return

    raise ConfigurationError(
        f"EXPORT_CONCURRENCY={settings.export_concurrency} x "
        f"MAX_DOCUMENT_BYTES={settings.max_document_bytes} x "
        f"{MEMORY_PER_DOCUMENT_FACTOR} + {_as_mib(MEMORY_BASE_OVERHEAD_BYTES)} "
        f"overhead = {_as_mib(budget)}, which exceeds this container's memory "
        f"limit of {_as_mib(limit)}. Either lower EXPORT_CONCURRENCY or raise "
        "resources.limits.memory. Refusing to start is deliberate: an OOMKill "
        "on an incremental run never converges, because manifest "
        "checkpointing is first-run-only by design — the run would die at the "
        "same document every hour, committing nothing, and the systemic-"
        "failure abort would not catch it because an OOMKill is not a sink "
        "failure."
    )


def _is_secret_field(name: str, annotation: object) -> bool:
    if annotation is SecretStr:
        return True
    if name in _ADDRESS_NOT_CREDENTIAL:
        return False
    return any(part in name for part in _SECRET_NAME_PARTS)


def _has_value(value: object) -> bool:
    if isinstance(value, SecretStr):
        return bool(value.get_secret_value())
    return bool(value)


def redacted_settings(settings: Settings) -> dict[str, str]:
    """Every field, safe to log.

    Secrets become [set]/[unset] rather than a flat [redacted]: the question
    an operator asks of a startup echo is "is the credential there at all?",
    and a uniform [redacted] cannot answer it — which pushes people to
    `docker exec ... env`, which prints the real value. Presence is not a
    secret.

    Non-secret strings still go through sanitize_sensitive_text, because a URL
    can carry userinfo (a user:password@ before the host).
    """
    out: dict[str, str] = {}
    for name, field in type(settings).model_fields.items():
        value = getattr(settings, name)
        if _is_secret_field(name, field.annotation):
            out[name] = _SET if _has_value(value) else _UNSET
        elif isinstance(value, str):
            out[name] = sanitize_sensitive_text(value) if value else _UNSET
        else:
            out[name] = str(value)
    return out


def log_redacted_config(settings: Settings) -> None:
    """One sorted key=value line at INFO, behind a stable prefix.

    One line rather than one per field so that
    `docker logs | grep 'content-external config'` yields a single complete
    record that can be diffed between two deployments.

    The resolved chunk geometry and its fingerprint ride along: a profile
    name says which preset, but only the numbers and the fingerprint say
    whether two deployments would chunk a document the same way.
    """
    fields = redacted_settings(settings)
    profile = settings.resolved_chunk_profile
    fields["chunk_geometry"] = (
        f"target={profile.target},overlap={profile.overlap},"
        f"min={profile.min},max={profile.max}"
    )
    fields["chunker_fingerprint"] = chunker_fingerprint(profile)
    logger.info(
        "%s %s",
        CONFIG_LOG_PREFIX,
        " ".join(f"{name}={value}" for name, value in sorted(fields.items())),
    )
    warn_on_ignored_manifest_store_settings(settings)


# The MANIFEST_STORE_* fields that only take effect once a backend is set.
_MANIFEST_STORE_ADDRESS_FIELDS = (
    "manifest_store_endpoint_url",
    "manifest_store_bucket",
    "manifest_store_prefix",
)


def ignored_manifest_store_settings(settings: Settings) -> list[str]:
    """MANIFEST_STORE_* variables set to a non-default value and then ignored,
    because MANIFEST_STORE_BACKEND is empty and the manifest store is
    inherited (D17)."""
    if not settings.manifest_store_is_inherited:
        return []
    return [
        name.upper()
        for name in _MANIFEST_STORE_ADDRESS_FIELDS
        if getattr(settings, name) != Settings.model_fields[name].default
    ]


def warn_on_ignored_manifest_store_settings(settings: Settings) -> None:
    """Warn, not refuse: inheritance is all-or-nothing by design, and refusing
    would break a values file that sets the recommended prefix ahead of the
    backend. But an operator who set MANIFEST_STORE_BUCKET and forgot the
    backend believes the manifest moved, and it did not — that must be said."""
    ignored = ignored_manifest_store_settings(settings)
    if ignored:
        logger.warning(
            "%s %s %s set but MANIFEST_STORE_BACKEND is empty, so %s ignored: "
            "the manifest stays in the object-store sink's own store under "
            "CONTENT_EXTERNAL_PREFIX. Set MANIFEST_STORE_BACKEND to move it.",
            CONFIG_LOG_PREFIX,
            ", ".join(ignored),
            "are" if len(ignored) > 1 else "is",
            "they are" if len(ignored) > 1 else "it is",
        )


def missing_destination_settings(settings: Settings) -> list[str]:
    """The variables CONTENT_EXTERNAL_STORE_BACKEND needs that are empty.

    The one list of what a destination store needs: stores/factory.py refuses
    a run on it, and warn_on_unconfigured_destination warns at startup from
    it, so the warning and the refusal always name the same variables.
    """
    if settings.content_external_store_backend == "azure_blob":
        required = {
            "AZURE_STORAGE_CONTAINER": settings.azure_storage_container,
            "VAULT_SECRET_PATH": settings.vault_secret_path,
        }
    else:
        required = {
            "EXTERNAL_S3_ENDPOINT_URL": settings.external_s3_endpoint_url,
            "EXTERNAL_S3_BUCKET_NAME": settings.external_s3_bucket_name,
            "EXTERNAL_S3_ACCESS_KEY_ID": (
                settings.external_s3_access_key_id.get_secret_value()
            ),
            "EXTERNAL_S3_SECRET_ACCESS_KEY": (
                settings.external_s3_secret_access_key.get_secret_value()
            ),
            "EXTERNAL_S3_REGION": settings.external_s3_region,
        }
    return [name for name, value in required.items() if not value]


def warn_on_unconfigured_destination(settings: Settings) -> None:
    """Warn, not refuse, when the object-store destination is incomplete.

    Startup deliberately does not require it (stores/factory.py builds the
    store per run), so /health comes up before a destination is configured.
    Without this the first sign is a `failed` run, up to an export interval
    later. Names only which variables are empty, never their values.
    """
    if settings.content_sink != "object_store":
        return
    missing = missing_destination_settings(settings)
    if missing:
        logger.warning(
            "%s CONTENT_EXTERNAL_STORE_BACKEND=%s but %s %s empty: every "
            "export, drain and reconcile will fail with ConfigurationError "
            "until %s set.",
            CONFIG_LOG_PREFIX,
            settings.content_external_store_backend,
            ", ".join(missing),
            "are" if len(missing) > 1 else "is",
            "they are" if len(missing) > 1 else "it is",
        )
