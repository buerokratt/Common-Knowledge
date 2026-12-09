"""The Azure AI Search indexer trigger: a run that changed the container asks
the indexer to run, a trigger that did not land stays pending for the next
run, and nothing about it ever changes a run's outcome.

The service is exercised with a fake `post` and a fake secrets reader; the
coordinator and the deletion operations through exporter_ops_world, with the
real services over an in-memory store.
"""

import json
import logging
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import requests
from pydantic import SecretStr

from exporter.api import config as config_module
from exporter.api.config import (
    ConfigurationError,
    Settings,
    load_settings,
    redacted_settings,
)
from exporter.services.backoff import BackoffPolicy
from exporter.services.manifest_service import ManifestService
from exporter.services.search_indexer import (
    AZURE_SEARCH_API_VERSION,
    PENDING_MARKER_FILENAME,
    IndexerTrigger,
    SearchIndexerSecrets,
)
from exporter.sinks.base import CredentialUnavailableError
from exporter_fakes import make_row
from exporter_ops_world import OpsWorld, text

ADMIN_KEY = "admin-key-c2VjcmV0LWFkbWluLWtleQ"
ENDPOINT = "https://{service_name}.search.windows.net"
SECRETS = SearchIndexerSecrets(
    service_name="ckb-search",
    indexer_name="content-indexer",
    admin_key=SecretStr(ADMIN_KEY),
)
SECRET_PATH = "content-external/azure_search"


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------


class _Response:
    def __init__(self, status: int) -> None:
        self.status_code = status
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)  # type: ignore[arg-type]


class _Azure:
    """Answers each run request with the next status, then 202."""

    def __init__(self, *answers: int | Exception) -> None:
        self._answers: Iterator[int | Exception] = iter(answers)
        self.calls: list[dict[str, object]] = []

    def post(self, url: str, **kwargs: object) -> _Response:
        self.calls.append({"url": url, **kwargs})
        answer = next(self._answers, 202)
        if isinstance(answer, Exception):
            raise answer
        return _Response(answer)


class _Secrets:
    def __init__(self, error: Exception | None = None) -> None:
        self.reads = 0
        self._error = error

    def __call__(self) -> SearchIndexerSecrets:
        self.reads += 1
        if self._error is not None:
            raise self._error
        return SECRETS


def _no_sleep(_: float) -> None:
    pass


def _trigger(
    work_dir: Path,
    azure: _Azure,
    *,
    secrets: Callable[[], SearchIndexerSecrets] = lambda: SECRETS,
    endpoint: str = ENDPOINT,
) -> IndexerTrigger:
    return IndexerTrigger(
        secrets=secrets,
        endpoint_template=endpoint,
        work_dir=work_dir,
        post=azure.post,
        policy=BackoffPolicy(max_attempts=3, base_delay=0, max_delay=0),
        sleep=_no_sleep,
    )


def _marker(work_dir: Path) -> Path:
    return work_dir / PENDING_MARKER_FILENAME


# --------------------------------------------------------------------------
# The trigger
# --------------------------------------------------------------------------


def test_a_change_runs_the_indexer_and_clears_the_marker(tmp_path: Path) -> None:
    azure = _Azure(202)
    trigger = _trigger(tmp_path, azure)

    assert trigger.after_run("run-1", changed=True, committed=True) == "triggered"

    assert len(azure.calls) == 1
    call = azure.calls[0]
    assert call["url"] == (
        "https://ckb-search.search.windows.net/indexers/content-indexer/run"
    )
    assert call["params"] == {"api-version": AZURE_SEARCH_API_VERSION}
    assert call["headers"] == {"api-key": ADMIN_KEY, "Content-Length": "0"}
    assert call["allow_redirects"] is False
    assert call["timeout"]
    assert not _marker(tmp_path).exists()


def test_nothing_changed_and_nothing_pending_asks_nothing(tmp_path: Path) -> None:
    azure = _Azure()
    secrets = _Secrets()
    trigger = _trigger(tmp_path, azure, secrets=secrets)

    assert trigger.after_run("run-1", changed=False, committed=True) == "not_needed"
    assert azure.calls == []
    assert secrets.reads == 0


def test_an_indexer_already_running_stays_pending_and_is_asked_again(
    tmp_path: Path,
) -> None:
    """The running pass may have listed the container before this run wrote
    to it, so a 409 is not a success: the next run, even one that changed
    nothing, asks again."""
    azure = _Azure(409)
    trigger = _trigger(tmp_path, azure)

    assert trigger.after_run("run-1", changed=True, committed=True) == (
        "already_running"
    )
    assert len(azure.calls) == 1  # a 409 is not retried within the run
    assert _marker(tmp_path).exists()

    assert trigger.after_run("run-2", changed=False, committed=True) == "triggered"
    assert len(azure.calls) == 2
    assert not _marker(tmp_path).exists()


def test_a_service_error_is_retried_then_left_pending(tmp_path: Path) -> None:
    azure = _Azure(503, 503, 503)
    trigger = _trigger(tmp_path, azure)

    assert trigger.after_run("run-1", changed=True, committed=True) == "failed"
    assert len(azure.calls) == 3
    assert _marker(tmp_path).exists()


def test_a_transient_error_absorbed_by_the_retry_still_triggers(
    tmp_path: Path,
) -> None:
    azure = _Azure(429, 202)
    trigger = _trigger(tmp_path, azure)

    assert trigger.after_run("run-1", changed=True, committed=True) == "triggered"
    assert len(azure.calls) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_a_refusal_is_not_retried(tmp_path: Path, status: int) -> None:
    azure = _Azure(status)
    trigger = _trigger(tmp_path, azure)

    assert trigger.after_run("run-1", changed=True, committed=True) == "failed"
    assert len(azure.calls) == 1
    assert _marker(tmp_path).exists()


def test_a_redirect_is_not_followed_and_not_success(tmp_path: Path) -> None:
    azure = _Azure(302)
    trigger = _trigger(tmp_path, azure)

    assert trigger.after_run("run-1", changed=True, committed=True) == "failed"
    assert _marker(tmp_path).exists()


def test_an_unreachable_service_is_failed_never_raised(tmp_path: Path) -> None:
    azure = _Azure(*[requests.ConnectionError("refused")] * 3)
    trigger = _trigger(tmp_path, azure)

    assert trigger.after_run("run-1", changed=True, committed=True) == "failed"
    assert _marker(tmp_path).exists()


def test_a_secret_vault_cannot_give_is_failed_never_raised(tmp_path: Path) -> None:
    azure = _Azure()
    secrets = _Secrets(CredentialUnavailableError("Vault refused the read"))
    trigger = _trigger(tmp_path, azure, secrets=secrets)

    assert trigger.after_run("run-1", changed=True, committed=True) == "failed"
    assert azure.calls == []
    assert _marker(tmp_path).exists()


def test_the_secret_is_read_on_every_trigger(tmp_path: Path) -> None:
    """Never cached, so a rotated admin key is picked up without a restart."""
    secrets = _Secrets()
    trigger = _trigger(tmp_path, _Azure(), secrets=secrets)

    trigger.after_run("run-1", changed=True, committed=True)
    trigger.after_run("run-2", changed=True, committed=True)

    assert secrets.reads == 2


def test_a_run_that_did_not_complete_only_marks_the_need(tmp_path: Path) -> None:
    azure = _Azure()
    trigger = _trigger(tmp_path, azure)

    assert trigger.after_run("run-1", changed=True, committed=False) == "pending"
    assert azure.calls == []
    marker = json.loads(_marker(tmp_path).read_text(encoding="utf-8"))
    assert marker["run_id"] == "run-1"

    # Still pending through another failed run that changed nothing...
    assert trigger.after_run("run-2", changed=False, committed=False) == "pending"
    # ...and the next one that completes triggers.
    assert trigger.after_run("run-3", changed=False, committed=True) == "triggered"
    assert len(azure.calls) == 1


def test_an_endpoint_without_the_placeholder_is_used_as_it_stands(
    tmp_path: Path,
) -> None:
    """A sovereign cloud's full host, or a test double."""
    azure = _Azure()
    trigger = _trigger(tmp_path, azure, endpoint="https://mock-search:8443/")

    trigger.after_run("run-1", changed=True, committed=True)

    assert azure.calls[0]["url"] == (
        "https://mock-search:8443/indexers/content-indexer/run"
    )


def test_a_plain_http_endpoint_is_refused_because_it_carries_the_admin_key(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="https://"):
        _trigger(
            tmp_path, _Azure(), endpoint="http://{service_name}.search.windows.net"
        )


def test_the_indexer_name_is_a_quoted_path_segment(tmp_path: Path) -> None:
    azure = _Azure()
    trigger = _trigger(
        tmp_path,
        azure,
        secrets=lambda: SearchIndexerSecrets(
            service_name="ckb-search",
            indexer_name="a/b?c",
            admin_key=SecretStr(ADMIN_KEY),
        ),
    )

    trigger.after_run("run-1", changed=True, committed=True)

    assert str(azure.calls[0]["url"]).endswith("/indexers/a%2Fb%3Fc/run")


def test_an_endpoint_that_is_not_a_url_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="AZURE_SEARCH_ENDPOINT"):
        _trigger(tmp_path, _Azure(), endpoint="{service_name}.search.windows.net")


def test_the_admin_key_is_never_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    trigger = _trigger(tmp_path, _Azure(503, 503, 503, 409, 403))

    trigger.after_run("run-1", changed=True, committed=True)
    trigger.after_run("run-2", changed=True, committed=True)
    trigger.after_run("run-3", changed=True, committed=True)
    trigger.after_run("run-4", changed=True, committed=True)

    assert "content-external indexer" in caplog.text
    assert ADMIN_KEY not in caplog.text
    assert ADMIN_KEY not in repr(SECRETS)


# --------------------------------------------------------------------------
# After an export
# --------------------------------------------------------------------------


@pytest.fixture
def azure() -> _Azure:
    return _Azure()


@pytest.fixture
def world(tmp_path: Path, azure: _Azure) -> OpsWorld:
    world = OpsWorld(tmp_path=tmp_path)
    world.indexer = _trigger(world.work_dir, azure)
    return world


def test_without_a_trigger_the_report_says_disabled(tmp_path: Path) -> None:
    world = OpsWorld(tmp_path=tmp_path)
    world.publish(("d1", text(12)))

    assert world.export("run-1").indexer_trigger == "disabled"


def test_an_export_that_published_triggers_the_indexer_once(
    world: OpsWorld, azure: _Azure, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    world.source.put(make_row("d1"), text(12))

    report = world.export("run-1")

    assert report.outcome == "success"
    assert report.indexer_trigger == "triggered"
    assert len(azure.calls) == 1
    run_lines = [
        r.message for r in caplog.records if "content-external run" in r.message
    ]
    assert any("indexer_trigger=triggered" in line for line in run_lines)


def test_an_unchanged_export_asks_nothing(world: OpsWorld, azure: _Azure) -> None:
    world.publish(("d1", text(12)))
    assert len(azure.calls) == 1

    report = world.export("run-1")

    assert report.outcome == "unchanged"
    assert report.indexer_trigger == "not_needed"
    assert len(azure.calls) == 1


def test_a_deletion_triggers_the_indexer(world: OpsWorld, azure: _Azure) -> None:
    world.publish(("d1", text(12)), ("d2", text(12)))
    world.move("d1", is_deleted=True)

    report = world.export("run-1")

    assert report.deleted_count == 1
    assert report.indexer_trigger == "triggered"
    assert len(azure.calls) == 2


def test_a_failed_trigger_never_fails_the_export_and_is_retried_next_tick(
    tmp_path: Path,
) -> None:
    azure = _Azure(403)
    world = OpsWorld(tmp_path=tmp_path)
    world.indexer = _trigger(world.work_dir, azure)
    world.source.put(make_row("d1"), text(12))

    first = world.export("run-1")
    assert (first.outcome, first.indexer_trigger) == ("success", "failed")

    # Nothing moved, so Gate 1 answers `unchanged` â€” and the pending trigger
    # is asked again.
    second = world.export("run-2")
    assert (second.outcome, second.indexer_trigger) == ("unchanged", "triggered")
    assert len(azure.calls) == 2


def test_an_export_that_failed_after_publishing_leaves_the_trigger_pending(
    world: OpsWorld, azure: _Azure, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.source.put(make_row("d1"), text(12))

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("the manifest store is down")

    with monkeypatch.context() as patch:
        patch.setattr(ManifestService, "commit", refuse)
        failed = world.export("run-1")

    assert failed.outcome == "failed"
    assert failed.indexer_trigger == "pending"
    assert azure.calls == []
    assert _marker(world.work_dir).exists()

    retried = world.export("run-2")
    assert (retried.outcome, retried.indexer_trigger) == ("success", "triggered")
    assert len(azure.calls) == 1


# --------------------------------------------------------------------------
# After a deletion operation
# --------------------------------------------------------------------------


def _failed_delete(world: OpsWorld) -> None:
    """d1 deleted in CKB; the destination refuses its delete in run-1."""
    world.publish(("d1", text(12)), ("d2", text(12)))
    world.move("d1", is_deleted=True)
    world.store.fail_delete_keys = set(world.keys_of("d1"))
    assert world.export("run-1").deletions_unresolved == 1
    world.store.fail_delete_keys.clear()


def test_a_drain_that_deleted_triggers_the_indexer(
    world: OpsWorld, azure: _Azure
) -> None:
    _failed_delete(world)
    calls = len(azure.calls)

    report = world.drain("drain-1")

    assert (report.outcome, report.deleted) == ("drained", 1)
    assert report.indexer_trigger == "triggered"
    assert len(azure.calls) == calls + 1
    recorded = json.loads(
        (world.work_dir / "last_drain.json").read_text(encoding="utf-8")
    )
    assert recorded["indexer_trigger"] == "triggered"


def test_a_dry_drain_asks_nothing(world: OpsWorld, azure: _Azure) -> None:
    _failed_delete(world)
    calls = len(azure.calls)

    report = world.drain("drain-1", dry_run=True)

    assert report.outcome == "dry_run"
    assert report.indexer_trigger == "not_needed"
    assert len(azure.calls) == calls


def test_a_purge_triggers_the_indexer(world: OpsWorld, azure: _Azure) -> None:
    world.publish(("d1", text(12)))
    calls = len(azure.calls)

    report = world.purge("purge-1")

    assert report.deleted == 1
    assert report.indexer_trigger == "triggered"
    assert len(azure.calls) == calls + 1


def test_a_reconcile_without_repair_asks_nothing(
    world: OpsWorld, azure: _Azure
) -> None:
    world.publish(("d1", text(12)))
    calls = len(azure.calls)

    report = world.reconcile("reconcile-1")

    assert report.indexer_trigger == "not_needed"
    assert len(azure.calls) == calls


def test_an_operation_retries_a_trigger_an_export_left_pending(
    tmp_path: Path,
) -> None:
    azure = _Azure(403)
    world = OpsWorld(tmp_path=tmp_path)
    world.indexer = _trigger(world.work_dir, azure)
    world.publish(("d1", text(12)))
    assert _marker(world.work_dir).exists()

    report = world.reconcile("reconcile-1")

    assert report.indexer_trigger == "triggered"
    assert not _marker(world.work_dir).exists()


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def _settings(**kwargs: object) -> Settings:
    return Settings(content_work_dir="/var/lib/content-external", **kwargs)  # pyright: ignore[reportArgumentType]


_AZURE_DESTINATION: dict[str, object] = {
    "content_external_store_backend": "azure_blob",
    "azure_search_vault_secret_path": SECRET_PATH,
}


def test_the_trigger_is_off_by_default(clean_env: None) -> None:
    settings = _settings()

    assert settings.search_indexer_enabled is False
    assert settings.azure_search_endpoint == ""


def test_the_trigger_needs_vault(clean_env: None) -> None:
    assert _settings(**_AZURE_DESTINATION).vault_is_required is True


def test_the_trigger_is_refused_on_an_s3_destination(clean_env: None) -> None:
    with pytest.raises(ValueError, match="AZURE_SEARCH_VAULT_SECRET_PATH"):
        _settings(azure_search_vault_secret_path=SECRET_PATH)


def test_the_trigger_is_refused_on_the_llm_module_sink() -> None:
    """Checked on the validator itself: a whole llm_module configuration
    would stop at its own matrix rows first."""
    settings = Settings.model_construct(
        content_sink="llm_module",
        content_external_store_backend="azure_blob",
        azure_search_vault_secret_path=SECRET_PATH,
    )

    with pytest.raises(ValueError, match="CONTENT_SINK=llm_module"):
        settings._check_search_indexer_destination()  # pyright: ignore[reportPrivateUsage]


def test_the_secret_path_is_echoed_not_redacted(clean_env: None) -> None:
    """A path in Vault's namespace is an address; hiding it would make a
    misconfigured deployment harder to diagnose."""
    assert (
        redacted_settings(_settings(**_AZURE_DESTINATION))[
            "azure_search_vault_secret_path"
        ]
        == SECRET_PATH
    )


def _constants(tmp_path: Path, body: str) -> list[Path]:
    path = tmp_path / "constants.ini"
    path.write_text(body, encoding="utf-8")
    return [path]


_BASE_CONSTANTS = (
    "CKB_RUUTER_INTERNAL=http://ruuter-internal:8089/ckb\nCKB_VAULT=http://vault:8200\n"
)


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONTENT_WORK_DIR", "/var/lib/content-external")
    monkeypatch.setenv("CONTENT_EXTERNAL_STORE_BACKEND", "azure_blob")
    monkeypatch.setenv("AZURE_SEARCH_VAULT_SECRET_PATH", SECRET_PATH)


@pytest.mark.parametrize(
    "line",
    [
        "",
        "AZURE_SEARCH_ENDPOINT=\n",
        "AZURE_SEARCH_ENDPOINT=ckb.example\n",
        "AZURE_SEARCH_ENDPOINT=http://{service_name}.search.windows.net\n",
    ],
)
def test_startup_refuses_the_trigger_without_an_endpoint(
    clean_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, line: str
) -> None:
    _enable(monkeypatch)

    with pytest.raises(ConfigurationError, match="AZURE_SEARCH_ENDPOINT"):
        load_settings(_constants(tmp_path, _BASE_CONSTANTS + line))


def test_the_endpoint_template_is_read_from_constants_ini(
    clean_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enable(monkeypatch)
    files = _constants(
        tmp_path, _BASE_CONSTANTS + f"AZURE_SEARCH_ENDPOINT={ENDPOINT}\n"
    )

    assert load_settings(files).azure_search_endpoint == ENDPOINT


def test_the_repo_constants_ini_ships_the_endpoint_empty(
    clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The search service's address is per deployment (Helm:
    contentExternal.azure.searchEndpoint), so the repo commits none. With the
    trigger switched on, the empty line must fail startup by name, never run
    without an address."""
    monkeypatch.setenv("CONTENT_WORK_DIR", "/var/lib/content-external")
    assert load_settings().azure_search_endpoint == ""

    _enable(monkeypatch)
    with pytest.raises(ConfigurationError, match="AZURE_SEARCH_ENDPOINT is empty"):
        load_settings()


def test_the_endpoint_is_not_required_while_the_trigger_is_off(
    clean_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CONTENT_WORK_DIR", "/var/lib/content-external")

    assert load_settings(
        _constants(tmp_path, _BASE_CONSTANTS)
    ).search_indexer_enabled is (False)


def test_wiring_builds_a_trigger_only_when_it_is_on(
    clean_env: None, tmp_path: Path
) -> None:
    from exporter.worker.wiring import build_indexer_trigger

    assert build_indexer_trigger(_settings(), work_dir=tmp_path) is None
    trigger = build_indexer_trigger(
        _settings(**_AZURE_DESTINATION, azure_search_endpoint=ENDPOINT),
        work_dir=tmp_path,
    )
    assert isinstance(trigger, IndexerTrigger)
    assert trigger.marker_path == tmp_path / PENDING_MARKER_FILENAME


# --------------------------------------------------------------------------
# The Vault secret
# --------------------------------------------------------------------------


class _VaultResponse:
    def __init__(self, status: int, payload: object) -> None:
        self.status_code = status
        self._payload = payload
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)  # type: ignore[arg-type]

    def json(self) -> object:
        return self._payload


def _vault(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, response: _VaultResponse
) -> tuple[Settings, list[dict[str, object]]]:
    token_file = tmp_path / "token"
    token_file.write_text("agent-token-1", encoding="utf-8")
    calls: list[dict[str, object]] = []

    def get(url: str, **kwargs: object) -> _VaultResponse:
        calls.append({"url": url, **kwargs})
        return response

    monkeypatch.setattr(config_module.requests, "get", get)
    settings = Settings.model_construct(
        ckb_vault="http://vault:8200",
        vault_token_path=str(token_file),
        azure_search_vault_secret_path=f"/{SECRET_PATH}/",
    )
    return settings, calls


def _secret(**overrides: object) -> _VaultResponse:
    data: dict[str, object] = {
        "service_name": " ckb-search ",
        "indexer_name": "content-indexer",
        "admin_key": ADMIN_KEY,
        **overrides,
    }
    return _VaultResponse(200, {"data": {"data": data}})


def test_the_secret_is_read_from_vault_with_the_agent_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings, calls = _vault(monkeypatch, tmp_path, _secret())

    secrets = config_module.fetch_search_indexer_secrets(settings)

    assert secrets == SECRETS
    assert ADMIN_KEY not in repr(secrets)
    assert calls[0]["url"] == f"http://vault:8200/v1/secret/data/{SECRET_PATH}"
    assert calls[0]["headers"] == {"X-Vault-Token": "agent-token-1"}


@pytest.mark.parametrize(
    ("response", "match"),
    [
        (_secret(admin_key="REPLACE_ME"), "placeholder in 'admin_key'"),
        (_secret(service_name="REPLACE_ME"), "placeholder in 'service_name'"),
        (_secret(indexer_name=""), "no 'indexer_name' value"),
        (_secret(admin_key=None), "no 'admin_key' value"),
        (
            _secret(service_name="https://ckb-search.search.windows.net"),
            "invalid 'service_name'",
        ),
        (_secret(service_name="Ckb_Search"), "invalid 'service_name'"),
        (_secret(service_name="evil.example.com#"), "invalid 'service_name'"),
        (_secret(indexer_name="../indexers"), "invalid 'indexer_name'"),
        (_VaultResponse(200, {"data": {}}), "unexpected shape"),
        (_VaultResponse(403, {}), "HTTP 403"),
    ],
)
def test_an_unusable_secret_is_refused_without_echoing_the_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    response: _VaultResponse,
    match: str,
) -> None:
    settings, _ = _vault(monkeypatch, tmp_path, response)

    with pytest.raises(CredentialUnavailableError, match=match) as excinfo:
        config_module.fetch_search_indexer_secrets(settings, sleep=_no_sleep)
    assert ADMIN_KEY not in str(excinfo.value)
    assert "agent-token-1" not in str(excinfo.value)


def test_an_unset_secret_path_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings, calls = _vault(monkeypatch, tmp_path, _secret())
    settings = settings.model_copy(update={"azure_search_vault_secret_path": ""})

    with pytest.raises(CredentialUnavailableError, match="not set"):
        config_module.fetch_search_indexer_secrets(settings)
    assert calls == []
